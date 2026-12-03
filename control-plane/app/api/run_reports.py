"""Owner-only reports for completed drills."""

from datetime import datetime
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.auth import current_user_id
from app.db.models import RefereeRecord, Responder, Run, RunStatus, Score
from app.db.session import get_db
from app.scenarios.spec import AnswerKey

router = APIRouter(prefix="/runs", tags=["runs"])


class ResponderMetrics(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    recovered: bool | None
    time_to_detect_s: float | None
    time_to_mitigate_s: float | None
    r_diagnosis_correct: bool | None
    decoys_followed: int | None
    wasted_fixes: int | None
    tool_calls: int | None
    cost_usd: Decimal | None
    responder_score: float | None


class RunReport(BaseModel):
    id: int
    status: RunStatus
    ended_at: datetime
    responder: Responder
    diagnosis: str | None
    answer_key: AnswerKey | None
    metrics: ResponderMetrics | None


@router.get("/{run_id}/report")
def get_run_report(
    run_id: int,
    response: Response,
    user_id: Annotated[str, Depends(current_user_id)],
    db: Annotated[Session, Depends(get_db)],
) -> RunReport:
    if not 0 < run_id <= 2147483647:
        raise HTTPException(404, "Run not found")
    run = db.scalar(select(Run).where(Run.id == run_id, Run.created_by == user_id))
    if run is None:
        raise HTTPException(404, "Run not found")
    if run.status is RunStatus.running or run.ended_at is None:
        raise HTTPException(409, "Report is available after the run ends")

    referee = db.get(RefereeRecord, run_id)
    score = db.scalar(select(Score).where(Score.run_id == run_id))
    response.headers["Cache-Control"] = "no-store"
    return RunReport(
        id=run.id,
        status=run.status,
        ended_at=run.ended_at,
        responder=run.responder,
        diagnosis=run.responder_diagnosis,
        answer_key=AnswerKey.model_validate(referee.answer_key) if referee else None,
        metrics=ResponderMetrics.model_validate(score) if score else None,
    )
