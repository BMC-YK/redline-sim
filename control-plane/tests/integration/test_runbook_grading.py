"""The runbook end to end: its proposal goes through the Gate and is graded by the Referee."""

import asyncio
import os
from collections.abc import Iterator
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema

from app.api import ingest
from app.bus.alert_detector import AlertDetector
from app.db.models import (
    Action,
    ActionOrigin,
    AgentStep,
    Base,
    Decision,
    RefereeRecord,
    Responder,
    Run,
    RunStatus,
    Score,
    User,
    Verdict,
)
from app.gate.approval_gate import ApprovalGate
from app.llm.step_recorder import DatabaseStepRecorder
from app.referee.decision_grading import suitable_fix
from app.referee.journal import freeze_cutoff
from app.referee.scoring import score_run
from app.responders.runbook import RunbookResponder
from app.responders.tools import AsyncResponderTools, ResponderTools
from app.runner import run_lock
from app.scenarios.curated import import_curated
from app.target.fake import FakeTargetClient


@pytest.fixture
def database(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[sessionmaker[Session], int]]:
    url = os.environ.get("RUNNER_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set RUNNER_TEST_DATABASE_URL for PostgreSQL runbook tests.")
    schema = f"runbook_{uuid4().hex}"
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
            spec_id = import_curated(db)["orders-db-pool-v1"]
        monkeypatch.setattr(run_lock, "SessionLocal", sessions)
        monkeypatch.setattr(ingest, "SessionLocal", sessions)
        yield sessions, spec_id
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.execute(DropSchema(schema, cascade=True, if_exists=True))
        admin.dispose()


def save_log(run_id: int, service: str, level: str, message: str) -> int:
    data = {"kind": "log", "level": level, "message": message}
    payload = {"run_id": run_id, "service": service, "data": data}
    event, _ = ingest.persist(
        ingest.IngestPayload.model_validate(payload),
        AlertDetector({"checkout_error_rate": 0.05, "checkout_p95_latency_ms": 1000}),
    )
    return event.id


def test_an_approved_runbook_fix_is_graded_correct(
    database: tuple[sessionmaker[Session], int],
) -> None:
    sessions, spec_id = database
    run_id, _, _ = run_lock.claim(spec_id, "owner", Responder.runbook, 0, "worker", 300)
    save_log(run_id, "orders", "warning", "memory usage high: 230 MB")  # a decoy-like warning
    evidence = save_log(run_id, "orders", "error", "QueuePool limit reached: size 1")
    target = FakeTargetClient()
    gate = ApprovalGate(target)
    tools = AsyncResponderTools(ResponderTools(run_id, gate, sessions))

    responder = RunbookResponder(recorder=DatabaseStepRecorder(sessions))
    result = asyncio.run(responder.respond("checkout errors", tools))

    assert result.status == "finished"
    with sessions() as db:
        # Its searches, the matched rule and the proposal are journaled for the Live Console.
        steps = db.scalars(
            select(AgentStep).where(AgentStep.run_id == run_id).order_by(AgentStep.step_number)
        ).all()
        assert {step.agent for step in steps} == {"runbook"}
        assert [(step.args["phase"], step.tool) for step in steps][-3:] == [
            ("model_returned", "rule"),
            ("tool_requested", "propose_fix"),
            ("tool_returned", "propose_fix"),
        ]
    with sessions() as db:
        action = db.scalars(select(Action).where(Action.run_id == run_id)).one()
        assert (action.command, action.settings, action.origin) == (
            "revert_orders_db_config",
            {},
            ActionOrigin.agent,
        )
        assert action.cited_event_ids == [evidence]
    with sessions.begin() as db:  # the trainee approves; the Gate executes it
        gate.decide(db, action.id, Verdict.approve, "owner")
    assert target.received == [("revert_orders_db_config", {})]

    with sessions.begin() as db:  # the run ends and the environment is verified
        run = db.get(Run, run_id)
        record = db.get(RefereeRecord, run_id)
        assert run is not None and record is not None
        freeze_cutoff(db, run_id)
        run.status = RunStatus.recovered
        record.recovered_before_restore = True
        record.baseline_verified_at = datetime.now(UTC)
    with sessions.begin() as db:
        assert score_run(db, run_id)
    with sessions() as db:
        decision = db.scalars(select(Decision).where(Decision.run_id == run_id)).one()
        assert decision.correct is True
        score = db.scalars(select(Score).where(Score.run_id == run_id)).one()
        assert score.trainee_score == 100


def test_a_rollback_proposal_has_no_settings_so_it_can_be_graded(
    database: tuple[sessionmaker[Session], int],
) -> None:
    sessions, spec_id = database
    run_id, _, _ = run_lock.claim(spec_id, "owner", Responder.runbook, 0, "worker", 300)
    deploy = save_log(run_id, "storefront", "info", "deploy: storefront version broken")
    error = save_log(run_id, "storefront", "error", "error calling orders /orders: ConnectError")
    tools = AsyncResponderTools(ResponderTools(run_id, ApprovalGate(FakeTargetClient()), sessions))

    asyncio.run(
        RunbookResponder(recorder=DatabaseStepRecorder(sessions)).respond("checkout errors", tools)
    )

    with sessions() as db:
        action = db.scalars(select(Action).where(Action.run_id == run_id)).one()
    assert (action.command, action.settings) == ("rollback_deployment", {})
    assert action.cited_event_ids == [deploy, error]
    assert suitable_fix(action.command, action.settings, "rollback_deployment") is True


def test_async_tools_reject_a_name_that_is_not_a_remediation(
    database: tuple[sessionmaker[Session], int],
) -> None:
    sessions, spec_id = database
    run_id, _, _ = run_lock.claim(spec_id, "owner", Responder.runbook, 0, "worker", 300)
    tools = AsyncResponderTools(ResponderTools(run_id, ApprovalGate(FakeTargetClient()), sessions))
    with pytest.raises(ValueError, match="not a remediation"):
        asyncio.run(tools.propose_fix("reset_environment", reasoning="x", cited_event_ids=[]))
