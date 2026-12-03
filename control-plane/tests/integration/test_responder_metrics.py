"""The responder's score metrics (US-05, US-07, US-08) and the live tool-call count."""

import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi import Response
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema

from app.api.run_progress import progress
from app.db.models import (
    Action,
    ActionOrigin,
    ActionRisk,
    ActionStatus,
    AgentStep,
    Base,
    Decision,
    RefereeRecord,
    Responder,
    Run,
    RunMutation,
    RunStatus,
    Score,
    Telemetry,
    TelemetryKind,
    User,
    Verdict,
)
from app.llm.client import CallMetadata
from app.referee.scoring import score_run
from app.responders.contracts import ResponderResult
from app.runner import run_lock
from app.scenarios.curated import import_curated


@pytest.fixture
def database(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[sessionmaker[Session], int]]:
    url = os.environ.get("RUNNER_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set RUNNER_TEST_DATABASE_URL for PostgreSQL scoring tests.")
    schema = f"metrics_{uuid4().hex}"
    admin = create_engine(url)
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    try:
        with admin.begin() as connection:
            connection.execute(CreateSchema(schema))
        Base.metadata.create_all(engine)
        sessions = sessionmaker(engine, expire_on_commit=False)
        with sessions.begin() as db:
            db.add(User(id="owner", email="owner@example.invalid"))
        with sessions() as db:
            # F4, with a storefront deploy (D2) and a slow storefront endpoint (D3) as decoys.
            spec = import_curated(db)["checkout-latency-v1"]
        monkeypatch.setattr(run_lock, "SessionLocal", sessions)
        yield sessions, spec
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.execute(DropSchema(schema, cascade=True, if_exists=True))
        admin.dispose()


def claim(spec: int) -> int:
    run_id, _, _ = run_lock.claim(spec, "owner", Responder.multi, 0, "worker", 300)
    return run_id


def propose(
    db: Session,
    run_id: int,
    command: str,
    at: datetime,
    status: ActionStatus = ActionStatus.denied,
    approved_at: datetime | None = None,
) -> None:
    action = Action(
        run_id=run_id,
        command=command,
        settings={},
        origin=ActionOrigin.agent,
        risk=ActionRisk.high,
        status=status,
        created_at=at,
    )
    db.add(action)
    if approved_at is not None:
        db.flush()
        db.add(
            Decision(
                action_id=action.id,
                run_id=run_id,
                created_by="owner",
                verdict=Verdict.approve,
                shown_at=at,
                decided_at=approved_at,
            )
        )


def inject_fault_at(db: Session, run_id: int, at: datetime) -> None:
    fault = db.scalars(
        select(RunMutation).where(
            RunMutation.run_id == run_id, RunMutation.command == "inject_fault"
        )
    ).one()
    fault.dispatched_at = fault.applied_at = at


def finish(db: Session, run_id: int, *, recovered: bool, after: timedelta) -> None:
    """End the run the way cleanup does: cutoff frozen, baseline verified, status final."""
    run = db.get(Run, run_id)
    record = db.get(RefereeRecord, run_id)
    assert run is not None and record is not None
    record.cutoff = run.started_at + after
    record.recovered_before_restore = recovered
    record.baseline_verified_at = datetime.now(UTC)
    run.status = RunStatus.recovered if recovered else RunStatus.unresolved


def test_scores_timings_usage_diagnosis_and_decoys(
    database: tuple[sessionmaker[Session], int],
) -> None:
    sessions, spec = database
    run_id = claim(spec)
    with sessions.begin() as db:
        run = db.get(Run, run_id)
        assert run is not None
        start = run.started_at
        run.responder_tool_calls = 7
        run.responder_cost_usd = Decimal("0.0123")
        db.add(
            Telemetry(
                run_id=run_id,
                service="orders",
                kind=TelemetryKind.metric,
                data={"name": "checkout_p95_latency_ms", "value": 2400},
                recorded_at=start + timedelta(seconds=12),
                alert_threshold=1000,
            )
        )
        inject_fault_at(db, run_id, start + timedelta(seconds=2))
        propose(db, run_id, "rollback_deployment", start + timedelta(seconds=30))  # lured
        propose(
            db,
            run_id,
            "enable_orders_timeout_fallback",
            start + timedelta(seconds=60),
            ActionStatus.executed,
            approved_at=start + timedelta(seconds=70),
        )
        finish(db, run_id, recovered=True, after=timedelta(seconds=90))
    with sessions.begin() as db:
        assert score_run(db, run_id)
    with sessions() as db:
        score = db.scalars(select(Score).where(Score.run_id == run_id)).one()
    # From the fault's injection (2 s): first alert at 12 s, the right fix approved at 70 s.
    assert (score.time_to_detect_s, score.time_to_mitigate_s) == (10.0, 68.0)
    assert (score.tool_calls, score.cost_usd) == (7, Decimal("0.0123"))
    assert score.r_diagnosis_correct is True
    # One wrong rollback followed both decoys: the deploy (D2) and the slow storefront page (D3).
    assert score.decoys_followed == 2


def test_an_unresolved_run_with_no_proposals_has_no_mitigation_or_diagnosis(
    database: tuple[sessionmaker[Session], int],
) -> None:
    sessions, spec = database
    run_id = claim(spec)
    with sessions.begin() as db:
        finish(db, run_id, recovered=False, after=timedelta(seconds=300))
    with sessions.begin() as db:
        assert score_run(db, run_id)
    with sessions() as db:
        score = db.scalars(select(Score).where(Score.run_id == run_id)).one()
    assert (score.time_to_detect_s, score.time_to_mitigate_s) == (None, None)
    assert (score.r_diagnosis_correct, score.decoys_followed) == (None, 0)


def test_without_a_reported_result_usage_comes_from_the_agent_journal(
    database: tuple[sessionmaker[Session], int],
) -> None:
    """Each tool call journals a request row and a result row (both named after the tool since
    RL-62), plus model rows; only the request rows count."""
    sessions, spec = database
    run_id = claim(spec)
    rows = [
        ("model_returned", "model", Decimal("0.004")),
        ("tool_requested", "search_logs", Decimal(0)),
        ("tool_returned", "search_logs", Decimal(0)),
        ("tool_requested", "read_metrics", Decimal(0)),
        ("tool_returned", "read_metrics", Decimal(0)),
        ("model_returned", "model", Decimal("0.006")),
    ]
    with sessions.begin() as db:
        for number, (phase, tool, cost) in enumerate(rows, start=1):
            db.add(
                AgentStep(
                    run_id=run_id,
                    step_number=number,
                    agent="investigator",
                    tool=tool,
                    args={"phase": phase},
                    result_summary="",
                    cost=cost,
                )
            )
    with sessions() as db:
        live = progress(run_id, "owner", db, Response())
    assert (live.tool_calls_used, live.cost_usd) == (2, 0.01)

    with sessions.begin() as db:
        finish(db, run_id, recovered=False, after=timedelta(seconds=60))
    with sessions.begin() as db:
        assert score_run(db, run_id)
    with sessions() as db:
        score = db.scalars(select(Score).where(Score.run_id == run_id)).one()
    assert (score.tool_calls, score.cost_usd) == (2, Decimal("0.0100"))


def test_the_runner_keeps_the_responders_reported_usage(
    database: tuple[sessionmaker[Session], int],
) -> None:
    sessions, spec = database
    run_id = claim(spec)
    assert not run_lock.stopping(run_id, "worker", running=True)
    calls = (
        CallMetadata("m", 1, estimated_cost_usd=Decimal("0.002")),
        CallMetadata("m", 1),  # cost unknown
        CallMetadata("m", 1, estimated_cost_usd=Decimal("0.003")),
    )
    run_lock.record_result(
        run_id, "worker", ResponderResult(" Slow inventory. ", 6, calls, "finished")
    )
    with sessions() as db:
        run = db.get(Run, run_id)
        assert run is not None
        assert run.responder_diagnosis == "Slow inventory."
        assert (run.responder_tool_calls, run.responder_cost_usd) == (6, Decimal("0.0050"))
