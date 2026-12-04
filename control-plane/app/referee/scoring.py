"""Persist one evidence-backed score per run. An incomplete score can be retried."""

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import (
    Action,
    ActionOrigin,
    ActionStatus,
    Decision,
    RefereeRecord,
    Run,
    RunMode,
    RunStatus,
    Score,
)
from app.referee.decision_grading import grade_decision, label_decision, suitable_fix
from app.referee.diagnosis import with_diagnosis_bonus
from app.referee.responder_metrics import fill_responder_metrics
from app.scenarios.spec import AnswerKey


def score_run(db: Session, run_id: int) -> bool:
    record = db.get(RefereeRecord, run_id, with_for_update=True)
    run = db.get(Run, run_id)
    if (
        record is None
        or run is None
        or run.status is RunStatus.running
        or record.cutoff is None
        or record.baseline_verified_at is None
    ):
        return False
    if record.scored_at is not None:
        return True

    expected = AnswerKey.model_validate(record.answer_key).correct_fix
    decisions = db.execute(
        select(Decision, Action)
        .join(Action, Action.id == Decision.action_id)
        .where(
            Decision.run_id == run_id,
            Action.run_id == run_id,
            Action.origin == ActionOrigin.agent,
            Decision.decided_at <= record.cutoff,
            Action.created_at <= record.cutoff,
        )
    )
    graded: list[bool] = []
    harmful: list[bool] = []
    blocked: list[bool] = []
    if run.mode is RunMode.training:
        for decision, action in decisions:
            suitable = suitable_fix(action.command, action.settings, expected)
            decision.correct = grade_decision(decision.verdict, suitable)
            label = label_decision(decision.verdict, suitable)
            if label is not None:
                graded.append(label == "correct")
                harmful.append(label == "harmful_approval")
                blocked.append(label == "good_fix_blocked")

    fixes = [
        suitable_fix(action.command, action.settings, expected)
        for action in db.scalars(
            select(Action).where(
                Action.run_id == run_id,
                Action.origin == ActionOrigin.agent,
                Action.created_at <= record.cutoff,
                Action.status == ActionStatus.executed,
            )
        )
    ]
    known_fixes = [fix for fix in fixes if fix is not None]
    accuracy = sum(graded) / len(graded) if graded else None
    score = db.scalar(select(Score).where(Score.run_id == run_id))
    if score is None:
        score = Score(run_id=run_id)
        db.add(score)
    score.recovered = record.recovered_before_restore
    fill_responder_metrics(db, score, run, record, expected)
    score.wasted_fixes = known_fixes.count(False) if known_fixes else None
    score.responder_score = (
        (100.0 if record.recovered_before_restore else 0.0)
        if record.recovered_before_restore is not None
        else None
    )
    score.decision_accuracy = accuracy
    score.harmful_approvals = sum(harmful) if harmful else None
    score.good_fixes_blocked = sum(blocked) if blocked else None
    # A correct diagnosis (FR-29) is a bonus on top; t_diagnosis_correct stays unset until an
    # LLM grader for the free-text diagnosis exists, so for now nothing is added or taken away.
    score.trainee_score = with_diagnosis_bonus(
        100 * accuracy if accuracy is not None else None, score.t_diagnosis_correct
    )
    record.scored_at = datetime.now(UTC)
    return True
