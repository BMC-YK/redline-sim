from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.auth import current_user_id
from app.db.models import Difficulty, ScenarioSpec, SpecSource
from app.db.session import get_db
from app.red_director.director import DirectorFailed, DirectorUnavailable, generate_scenario

router = APIRouter(prefix="/scenarios", tags=["scenarios"])


class ScenarioSummary(BaseModel):
    id: int
    title: str
    difficulty: Difficulty


@router.get("")
def list_scenarios(db: Annotated[Session, Depends(get_db)]) -> list[ScenarioSummary]:
    rows = db.execute(
        select(ScenarioSpec.id, ScenarioSpec.title, ScenarioSpec.difficulty)
        .where(ScenarioSpec.validated.is_(True))
        .order_by(ScenarioSpec.id)
    )
    return [ScenarioSummary(id=row.id, title=row.title, difficulty=row.difficulty) for row in rows]


class GenerateScenarioRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    difficulty: Difficulty


@router.post("/generate", status_code=201)
def generate(
    body: GenerateScenarioRequest,
    db: Annotated[Session, Depends(get_db)],
    _user_id: Annotated[str, Depends(current_user_id)],
) -> ScenarioSummary:
    try:
        spec = generate_scenario(body.difficulty)
    except DirectorUnavailable:
        raise HTTPException(503, "Scenario generation is unavailable") from None
    except DirectorFailed:
        raise HTTPException(502, "Scenario selection failed") from None

    row = ScenarioSpec(
        **spec.model_dump(exclude={"difficulty"}, mode="json"),
        difficulty=spec.difficulty,
        source=SpecSource.generated,
        validated=True,
    )
    with db.begin():
        db.add(row)
        db.flush()
        return ScenarioSummary(id=row.id, title=row.title, difficulty=row.difficulty)
