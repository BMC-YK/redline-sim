"""Owner-only reports for completed drills."""

from datetime import datetime
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.auth import current_user_id
from app.db.models import (
    Action,
    ActionOrigin,
    Decision,
    Difficulty,
    Postmortem,
    RefereeRecord,
    Responder,
    Run,
    RunMode,
    RunStatus,
    Score,
    Verdict,
)
from app.db.session import get_db
from app.referee.diagnosis import saved_diagnosis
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


class TraineeDecisionReport(BaseModel):
    id: int
    command: str
    verdict: Verdict
    correct: bool | None
    grade_reason: str
    trainee_reason: str | None
    shown_at: datetime
    decided_at: datetime | None


def explain_grade(verdict: Verdict, correct: bool | None, grading_pending: bool) -> str:
    if correct is None:
        return (
            "The Referee has not finished grading yet."
            if grading_pending
            else "The Referee did not assign a grade to this decision."
        )
    if verdict is Verdict.approve:
        if correct:
            return "You approved a fix that matched the answer key."
        return "You approved a fix that did not match the answer key."
    if correct:
        return "You denied a fix that did not match the answer key."
    return "You denied the fix expected by the answer key."


def trainee_decisions(db: Session, run: Run, grading_pending: bool) -> list[TraineeDecisionReport]:
    if run.mode is not RunMode.training:
        return []
    rows = db.execute(
        select(Decision, Action.command)
        .join(Action, (Action.id == Decision.action_id) & (Action.run_id == Decision.run_id))
        .where(
            Decision.run_id == run.id,
            Decision.created_by == run.created_by,
            Decision.verdict.in_((Verdict.approve, Verdict.deny)),
            Action.origin == ActionOrigin.agent,
        )
        .order_by(Decision.decided_at, Decision.id)
    )
    result = []
    for decision, command in rows:
        correct = None if grading_pending else decision.correct
        result.append(
            TraineeDecisionReport(
                id=decision.id,
                command=command,
                verdict=decision.verdict,
                correct=correct,
                grade_reason=explain_grade(decision.verdict, correct, grading_pending),
                trainee_reason=decision.reason,
                shown_at=decision.shown_at,
                decided_at=decision.decided_at,
            )
        )
    return result


class TraineeDiagnosisReport(BaseModel):
    text: str
    # None until graded: an LLM grader is still to come (the bonus needs it).
    correct: bool | None


class ReportScenario(BaseModel):
    title: str
    difficulty: Difficulty


class RunReport(BaseModel):
    id: int
    status: RunStatus
    started_at: datetime
    ended_at: datetime
    responder: Responder
    mode: RunMode
    scenario: ReportScenario
    diagnosis: str | None
    answer_key: AnswerKey | None
    # The trainee's optional diagnosis (FR-29), shown beside the answer key.
    trainee_diagnosis: TraineeDiagnosisReport | None
    metrics: ResponderMetrics | None
    # What the Scribe's postmortem cost (US-08); the Debrief adds it to the responder's.
    postmortem_cost_usd: Decimal | None
    trainee_score: float | None
    tool_calls_cap: int | None
    grading_pending: bool
    trainee_decisions: list[TraineeDecisionReport]


def require_finished_run(db: Session, run_id: int, user_id: str) -> Run:
    if not 0 < run_id <= 2147483647:
        raise HTTPException(404, "Run not found")
    run = db.scalar(select(Run).where(Run.id == run_id, Run.created_by == user_id))
    if run is None:
        raise HTTPException(404, "Run not found")
    if run.status is RunStatus.running or run.ended_at is None:
        raise HTTPException(409, "Report is available after the run ends")
    return run


@router.get("/{run_id}/report")
def get_run_report(
    run_id: int,
    response: Response,
    user_id: Annotated[str, Depends(current_user_id)],
    db: Annotated[Session, Depends(get_db)],
) -> RunReport:
    run = require_finished_run(db, run_id, user_id)
    assert run.ended_at is not None

    referee = db.get(RefereeRecord, run_id)
    grading_pending = referee is not None and referee.scored_at is None
    answer_key = AnswerKey.model_validate(referee.answer_key) if referee else None
    score = db.scalar(select(Score).where(Score.run_id == run_id))
    response.headers["Cache-Control"] = "no-store"
    return RunReport(
        id=run.id,
        status=run.status,
        started_at=run.started_at,
        ended_at=run.ended_at,
        responder=run.responder,
        mode=run.mode,
        scenario=ReportScenario(title=run.spec.title, difficulty=run.spec.difficulty),
        diagnosis=run.responder_diagnosis,
        answer_key=answer_key,
        trainee_diagnosis=(
            TraineeDiagnosisReport(
                text=text,
                correct=None if grading_pending or score is None else score.t_diagnosis_correct,
            )
            if (text := saved_diagnosis(run)) is not None
            else None
        ),
        metrics=ResponderMetrics.model_validate(score) if score else None,
        postmortem_cost_usd=db.scalar(
            select(Postmortem.cost_usd).where(Postmortem.run_id == run_id)
        ),
        trainee_score=(
            score.trainee_score
            if score is not None and run.mode is RunMode.training and not grading_pending
            else None
        ),
        tool_calls_cap=run.tool_calls_cap,
        grading_pending=grading_pending,
        trainee_decisions=trainee_decisions(db, run, grading_pending),
    )
