"""The responder's half of the score (US-05, US-07, US-08), filled in by ``score_run``.

Timings start at fault injection (US-18):

- time to detect: from the fault's injection to the run's first alert
- time to mitigate: from the fault's injection to when the answer key's fix ran (its approval,
  or its submission when it needed none), if the run recovered; when it recovered another way,
  to the cutoff
- tool calls and cost: what the responder reported (``Run.responder_tool_calls`` and
  ``Run.responder_cost_usd``), else the agent journal
- diagnosis correct: did the responder propose the answer key's fix (None if it proposed none)
- decoys followed: how many decoys lured the responder into proposing the fix they point at
"""

from collections.abc import Iterable, Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.commands.remediations import REMEDIES, RollbackDeployment
from app.db.models import (
    Action,
    ActionOrigin,
    ActionStatus,
    AgentStep,
    Decision,
    RefereeRecord,
    Run,
    RunMutation,
    Score,
    Telemetry,
)


def fill_responder_metrics(
    db: Session, score: Score, run: Run, record: RefereeRecord, expected_fix: str
) -> None:
    cutoff = record.cutoff
    assert cutoff is not None
    injected = db.scalar(
        select(func.min(RunMutation.applied_at)).where(
            RunMutation.run_id == run.id, RunMutation.command == "inject_fault"
        )
    )
    start = injected or run.started_at
    first_alert = db.scalar(
        select(func.min(Telemetry.recorded_at)).where(
            Telemetry.run_id == run.id,
            Telemetry.alert_threshold.is_not(None),
            Telemetry.recorded_at >= start,
            Telemetry.recorded_at <= cutoff,
        )
    )
    score.time_to_detect_s = _seconds(start, first_alert)
    score.time_to_mitigate_s = None
    if record.recovered_before_restore:
        fixed = db.execute(
            select(Action.created_at, Decision.decided_at)
            .outerjoin(Decision, Decision.action_id == Action.id)
            .where(
                Action.run_id == run.id,
                Action.origin == ActionOrigin.agent,
                Action.command == expected_fix,
                Action.status == ActionStatus.executed,
                Action.created_at <= cutoff,
            )
            .order_by(Action.created_at)
            .limit(1)
        ).first()
        mitigated = (fixed.decided_at or fixed.created_at) if fixed else cutoff
        score.time_to_mitigate_s = _seconds(start, mitigated)
    score.tool_calls = run.responder_tool_calls
    if score.tool_calls is None:
        score.tool_calls = db.scalar(
            select(func.count())
            .select_from(AgentStep)
            .where(AgentStep.run_id == run.id, AgentStep.args["phase"].astext == "tool_requested")
        )
    score.cost_usd = run.responder_cost_usd
    if score.cost_usd is None:
        score.cost_usd = db.scalar(
            select(func.coalesce(func.sum(AgentStep.cost), Decimal(0))).where(
                AgentStep.run_id == run.id
            )
        )

    proposed = set(
        db.scalars(
            select(Action.command).where(
                Action.run_id == run.id,
                Action.origin == ActionOrigin.agent,
                Action.created_at <= cutoff,
            )
        )
    )
    score.r_diagnosis_correct = (expected_fix in proposed) if proposed else None
    score.decoys_followed = decoys_followed(run.spec.decoys, proposed - {expected_fix})


def decoys_followed(decoys: Iterable[Mapping[str, Any]], wrong_fixes: set[str]) -> int:
    """Decoys whose lure fix the responder proposed (a D4 alert text names no service, so it
    can't be traced to a fix)."""
    return sum(1 for decoy in decoys if lures(decoy) & wrong_fixes)


def lures(decoy: Mapping[str, Any]) -> set[str]:
    """The fixes a decoy points at: a D2 deploy invites a rollback; D1 warnings and D3's slow
    storefront endpoint invite the fixes for the service they appear on."""
    kind = decoy.get("kind")
    if kind == "d2_innocent_deploy":
        return {RollbackDeployment.name}
    service = decoy.get("service") or ("storefront" if kind == "d3_slow_side_endpoint" else None)
    if service is None:
        return set()
    return {remedy.command.name for remedy in REMEDIES if service in remedy.services}


def _seconds(start: datetime, end: datetime | None) -> float | None:
    return max(0.0, (end - start).total_seconds()) if end is not None else None
