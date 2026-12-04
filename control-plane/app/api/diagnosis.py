"""POST /runs/{run_id}/diagnosis (#9, US-21, FR-29): the trainee's optional diagnosis.

The run's owner can write it, change it or clear it (empty text) until the run's cleanup
begins. It goes to the Referee and the Debrief only, never to the responder agents, and the
answer never says whether it's right (FR-13 keeps the answer key out of a live run).
"""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.auth import current_user_id
from app.db.models import RefereeRecord, Run, RunStatus
from app.db.session import get_db
from app.referee.diagnosis import Diagnosis

router = APIRouter(prefix="/runs", tags=["runs"])


class SavedDiagnosis(BaseModel):
    text: str | None
    saved_at: datetime


class DiagnosisClosed(BaseModel):
    detail: str


@router.post(
    "/{run_id}/diagnosis",
    responses={404: {"model": DiagnosisClosed}, 409: {"model": DiagnosisClosed}},
)
def save_diagnosis(
    run_id: int,
    guess: Diagnosis,
    user_id: Annotated[str, Depends(current_user_id)],
    db: Annotated[Session, Depends(get_db)],
) -> SavedDiagnosis:
    if not 0 < run_id <= 2147483647:
        raise HTTPException(404, "Run not found")
    run = db.scalar(
        select(Run).where(Run.id == run_id, Run.created_by == user_id).with_for_update()
    )
    if run is None:
        raise HTTPException(404, "Run not found")
    referee = db.get(RefereeRecord, run_id)
    # Once cleanup has frozen the run (its cutoff), the guess is part of the record.
    if run.status is not RunStatus.running or (referee is not None and referee.cutoff):
        raise HTTPException(409, "The run has ended, so the diagnosis can no longer change")
    saved_at = datetime.now(UTC)
    run.trainee_diagnosis = guess.text or None
    run.trainee_diagnosed_at = saved_at
    db.commit()
    return SavedDiagnosis(text=run.trainee_diagnosis, saved_at=saved_at)
