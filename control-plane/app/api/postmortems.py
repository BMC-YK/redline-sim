"""Read and edit a completed run's postmortem and resolve its evidence citations."""

import re
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.auth import current_user_id
from app.api.run_reports import require_finished_run
from app.db.models import Postmortem, Telemetry, TelemetryKind
from app.db.session import get_db

router = APIRouter(prefix="/runs", tags=["runs"])
CITATION_GROUP = re.compile(
    r"\[((?:(?:event|evidence)[ :#]+|[#^])?[1-9][0-9]{0,18}"
    r"(?:[ \t]*,[ \t]*#[1-9][0-9]{0,18})*)\]",
    re.I,
)
CITATION_ID = re.compile(r"[1-9][0-9]{0,18}")
MAX_EVENT_ID = 2**63 - 1


class PostmortemEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    markdown: Annotated[str, Field(min_length=1)]

    @field_validator("markdown")
    @classmethod
    def validate_text(cls, value: str) -> str:
        if not value.strip() or "\x00" in value:
            raise ValueError("Postmortem text must be nonempty and contain no null characters")
        return value


class PostmortemCitation(BaseModel):
    id: str
    service: str
    kind: TelemetryKind
    recorded_at: datetime
    summary: str


class PostmortemView(BaseModel):
    run_id: int
    markdown: str
    generated_at: datetime
    edited_at: datetime | None
    citations: list[PostmortemCitation]


def resolve_citations(
    db: Session, run_id: int, markdown: str, *, require_all: bool = False
) -> list[PostmortemCitation]:
    ids = {
        int(event_id)
        for group in CITATION_GROUP.findall(markdown)
        for event_id in CITATION_ID.findall(group)
    }
    if not ids:
        return []
    events = list(
        db.scalars(
            select(Telemetry)
            .where(
                Telemetry.run_id == run_id,
                Telemetry.id.in_(event_id for event_id in ids if event_id <= MAX_EVENT_ID),
            )
            .order_by(Telemetry.id)
        )
    )
    if require_all and {event.id for event in events} != ids:
        raise HTTPException(422, "Every citation must refer to telemetry from this run")
    return [
        PostmortemCitation(
            id=str(event.id),
            service=event.service,
            kind=event.kind,
            recorded_at=event.recorded_at,
            summary=(
                str(event.data.get("message", ""))
                if event.kind is TelemetryKind.log
                else f"{event.data.get('name', '')}: {event.data.get('value', '')}"
            ),
        )
        for event in events
    ]


def view(postmortem: Postmortem, citations: list[PostmortemCitation]) -> PostmortemView:
    return PostmortemView(
        run_id=postmortem.run_id,
        markdown=postmortem.markdown,
        generated_at=postmortem.generated_at,
        edited_at=postmortem.edited_at,
        citations=citations,
    )


UserId = Annotated[str, Depends(current_user_id)]
Database = Annotated[Session, Depends(get_db)]


@router.get("/{run_id}/postmortem")
def get_postmortem(
    run_id: int, response: Response, user_id: UserId, db: Database
) -> PostmortemView | None:
    require_finished_run(db, run_id, user_id)
    postmortem = db.scalar(select(Postmortem).where(Postmortem.run_id == run_id))
    response.headers["Cache-Control"] = "no-store"
    if postmortem is None:
        return None
    return view(postmortem, resolve_citations(db, run_id, postmortem.markdown))


@router.put("/{run_id}/postmortem")
def edit_postmortem(
    run_id: int, body: PostmortemEdit, response: Response, user_id: UserId, db: Database
) -> PostmortemView:
    with db.begin():
        require_finished_run(db, run_id, user_id)
        postmortem = db.scalar(
            select(Postmortem).where(Postmortem.run_id == run_id).with_for_update()
        )
        if postmortem is None:
            raise HTTPException(404, "No postmortem has been generated")
        citations = resolve_citations(db, run_id, body.markdown, require_all=True)
        if postmortem.markdown != body.markdown:
            postmortem.markdown = body.markdown
            postmortem.edited_by = user_id
            postmortem.edited_at = datetime.now(UTC)
        result = view(postmortem, citations)
    response.headers["Cache-Control"] = "no-store"
    return result
