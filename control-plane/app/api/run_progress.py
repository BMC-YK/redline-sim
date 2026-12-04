"""Public run timing and recorded usage; never expose the referee answer key."""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.api.auth import current_user_id
from app.db.models import (
    AgentStep,
    RefereeRecord,
    Run,
    RunMutation,
    RunReservation,
    RunStatus,
    Score,
    Telemetry,
)
from app.db.session import get_db

router = APIRouter(prefix="/runs", tags=["runs"])


class RunProgress(BaseModel):
    run_id: int
    status: RunStatus
    server_time: datetime
    started_at: datetime
    # When the fault was injected, after the healthy lead-in. Incident timers start here (US-18).
    injected_at: datetime | None = None
    execution_ended_at: datetime | None
    detection_seconds: float | None
    mitigation_seconds: float | None
    time_cap_seconds: float | None
    tool_calls_used: int | None
    tool_calls_cap: int | None = None
    cost_usd: float | None
    cost_cap_usd: float | None = None


@router.get("/{run_id}/progress", response_model=RunProgress)
def progress(
    run_id: int,
    user_id: Annotated[str, Depends(current_user_id)],
    db: Annotated[Session, Depends(get_db)],
    response: Response,
) -> RunProgress:
    response.headers["Cache-Control"] = "no-store"
    run = db.get(Run, run_id)
    if run is None or run.created_by != user_id:
        raise HTTPException(404, "Run not found")
    lease = db.scalar(select(RunReservation).where(RunReservation.run_id == run_id))
    score = db.scalar(select(Score).where(Score.run_id == run_id))
    record = db.get(RefereeRecord, run_id)
    end = (record.cutoff if record else None) or run.ended_at
    injected = db.scalar(
        select(func.min(RunMutation.applied_at)).where(
            RunMutation.run_id == run_id, RunMutation.command == "inject_fault"
        )
    )
    # Scoring measures from injection too (app/referee/responder_metrics.py).
    start = injected or run.started_at
    detected = db.scalar(
        select(func.min(Telemetry.recorded_at)).where(
            Telemetry.run_id == run_id,
            Telemetry.alert_threshold.is_not(None),
            Telemetry.recorded_at >= start,
            *([Telemetry.recorded_at <= end] if end else []),
        )
    )
    detection = score.time_to_detect_s if score else None
    if detection is None and detected is not None:
        detection = max(0.0, (detected - start).total_seconds())
    mitigation = score.time_to_mitigate_s if score else None
    # Recovery was checked before cleanup. The cutoff is the recorded boundary;
    # cleanup completion is not an incident mitigation timestamp.
    if (
        mitigation is None
        and record is not None
        and record.recovered_before_restore
        and record.cutoff is not None
    ):
        mitigation = max(0.0, (record.cutoff - start).total_seconds())
    steps = db.scalar(select(func.count()).select_from(AgentStep).where(AgentStep.run_id == run_id))
    calls = score.tool_calls if score else None
    cost = score.cost_usd if score else None
    if steps:
        if calls is None:
            calls = db.scalar(
                select(func.count())
                .select_from(AgentStep)
                .where(
                    AgentStep.run_id == run_id,
                    # One row per tool call. Since RL-62 the tool column holds the tool's name
                    # on both the request and the result row (and "model" on replies), so the
                    # phase is what identifies a call.
                    or_(
                        AgentStep.args["phase"].astext == "tool_requested",
                        AgentStep.tool == "agent_loop:tool_requested",
                    ),
                )
            )
        if cost is None:
            cost = db.scalar(select(func.sum(AgentStep.cost)).where(AgentStep.run_id == run_id))
    return RunProgress(
        run_id=run.id,
        status=run.status,
        server_time=datetime.now(UTC),
        started_at=run.started_at,
        injected_at=injected,
        execution_ended_at=end,
        detection_seconds=detection,
        mitigation_seconds=mitigation,
        time_cap_seconds=max(0.0, (lease.deadline - run.started_at).total_seconds())
        if lease is not None and lease.deadline is not None
        else None,
        tool_calls_used=calls,
        tool_calls_cap=run.tool_calls_cap,
        cost_usd=float(cost) if cost is not None else None,
    )
