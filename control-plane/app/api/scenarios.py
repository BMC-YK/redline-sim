from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Difficulty, ScenarioSpec
from app.db.session import get_db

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
