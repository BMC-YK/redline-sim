import asyncio
import json
import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema

from app.api import ingest
from app.bus.alert_detector import AlertDetector
from app.commands.remediations import EnableOrdersTimeoutFallback as LowRiskFix
from app.commands.remediations import RevertOrdersDbConfig as RiskyFix
from app.db.models import (
    Action,
    ActionOrigin,
    ActionStatus,
    AgentStep,
    ApprovalPolicy,
    Base,
    Decision,
    Responder,
    Run,
    RunMode,
    RunStatus,
    Telemetry,
    User,
    Verdict,
)
from app.gate.approval_gate import ApprovalGate, RunNotAcceptingActionsError
from app.llm.agent_loop import AgentConfig, AgentLoop
from app.llm.client import CallMetadata, LLMResult
from app.llm.fake_client import FakeLLMClient
from app.llm.step_recorder import DatabaseStepRecorder
from app.main import app
from app.responders.tools import ResponderTools, search_terms
from app.scenarios.curated import import_curated
from app.target.client import TargetError
from app.target.fake import FakeTargetClient


@pytest.fixture
def sessions(monkeypatch: pytest.MonkeyPatch) -> Iterator[sessionmaker[Session]]:
    url = os.environ.get("RUNNER_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set RUNNER_TEST_DATABASE_URL for PostgreSQL responder tool tests.")
    schema = f"tools_{uuid4().hex}"
    admin = create_engine(url)
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    try:
        with admin.begin() as connection:
            connection.execute(CreateSchema(schema))
        Base.metadata.create_all(engine)
        factory = sessionmaker(engine, expire_on_commit=False)
        with factory() as db:
            spec = import_curated(db)["orders-db-pool-v1"]
        with factory.begin() as db:
            db.add(User(id="owner", email="owner@example.invalid"))
            db.flush()
            for run_id in (1, 2):
                db.add(
                    Run(
                        id=run_id,
                        spec_id=spec,
                        created_by="owner",
                        responder=Responder.single,
                        mode=RunMode.training,
                        approval_policy=ApprovalPolicy.manual,
                        seed=0,
                    )
                )
        monkeypatch.setattr(ingest, "SessionLocal", factory)
        yield factory
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.execute(DropSchema(schema, cascade=True, if_exists=True))
        admin.dispose()


def save(data: dict[str, Any], *, run_id: int = 1, service: str = "orders") -> int:
    event, _ = ingest.persist(
        ingest.IngestPayload.model_validate({"run_id": run_id, "service": service, "data": data}),
        AlertDetector({"checkout_error_rate": 0.05, "checkout_p95_latency_ms": 1000}),
    )
    return event.id


def log(message: str, **fields: Any) -> dict[str, Any]:
    return {"kind": "log", "level": "info", "message": message, **fields}


def test_agent_loop_journals_multiple_invocations(sessions: sessionmaker[Session]) -> None:
    client = FakeLLMClient(
        [
            LLMResult(
                json.dumps({"message": "done", "tool_calls": []}),
                CallMetadata("test", 1, input_tokens=10, output_tokens=2),
            )
            for _ in range(2)
        ]
    )
    loop = AgentLoop(client, DatabaseStepRecorder(sessions))
    for agent in ("first_responder", "investigator"):
        result = asyncio.run(
            loop.run(
                AgentConfig(
                    run_id=1,
                    agent=agent,
                    system_prompt="Investigate",
                    run_context={},
                    tools=(),
                    model="test",
                    token_budget=100,
                )
            )
        )
        assert result.stop_reason == "completed"
    with sessions() as db:
        steps = list(db.scalars(select(AgentStep).order_by(AgentStep.step_number)))
        assert [step.step_number for step in steps] == list(range(1, 9))
        assert len({step.args["loop_id"] for step in steps}) == 2
        assert sum(step.tokens_in for step in steps) == 20
        assert sum(step.tokens_out for step in steps) == 4
        assert steps[-1].args["state"]["stop_reason"] == "completed"
        assert steps[-1].agent == "investigator"


def test_structured_logs_round_trip_through_ingest(
    sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    token = uuid4().hex
    monkeypatch.setenv("TELEMETRY_SERVICE_TOKEN", token)
    headers = {"Authorization": f"Bearer {token}"}
    tools = ResponderTools(1, ApprovalGate(FakeTargetClient()), sessions)
    with TestClient(app) as client:
        for context in (
            {"kind": "deploy", "version": "v2"},
            {"kind": "config", "values": {"pool_size": 1, "fallback": False}},
        ):
            body = {"run_id": 1, "service": "orders", "data": log("Update", context=context)}
            assert client.post("/ingest", headers=headers, json=body).status_code == 204
        invalid = {"run_id": 1, "service": "orders", "data": log("Bad", context={"kind": "deploy"})}
        assert client.post("/ingest", headers=headers, json=invalid).status_code == 422
    assert tools.list_deploys()[0]["data"]["context"]["version"] == "v2"


def test_reads_use_saved_evidence_and_isolate_runs(sessions: sessionmaker[Session]) -> None:
    target = FakeTargetClient()
    tools = ResponderTools(1, ApprovalGate(target), sessions)
    match = save(log("POOL at 100%_capacity", level="warning"))
    save(log("pool at 100XXcapacity", level="warning"))
    save(log("POOL at 100%_capacity", level="warning"), run_id=2)
    save(log("POOL at 100%_capacity"), service="inventory")
    metric = {"kind": "metric", "name": "checkout_error_rate", "value": 0.2}
    metric_id = save(metric)
    save(metric, run_id=2)
    save({**metric, "name": "checkout_p95_latency_ms", "value": 1500})
    deploy = save(log("Deployed", context={"kind": "deploy", "version": "v2"}))
    target_deploy = save(log("deploy: orders version v2.3.1"))  # the target's own format
    save(log("Deployed", context={"kind": "deploy", "version": "other"}), run_id=2)
    save(log("Deployed v3"))
    save(log("redeploy: not a deploy line"))
    save(log("Config", context={"kind": "config", "values": {"pool_size": 10}}))
    save(log("Config", context={"kind": "config", "values": {"pool_size": 1}}))
    save(log("Config", context={"kind": "config", "values": {"pool_size": 99}}), run_id=2)
    save(log("Config", context={"kind": "config", "values": {}}), service="storefront")

    # Equal timestamps still have a stable newest-first order.
    with sessions.begin() as db:
        for row in db.scalars(select(Telemetry)):
            row.recorded_at = datetime(2026, 1, 1, tzinfo=UTC)

    logs = tools.search_logs("pool at 100%_", service="orders", level="warning")
    assert [row["id"] for row in logs] == [match]
    assert datetime.fromisoformat(logs[0]["recorded_at"]) == datetime(2026, 1, 1, tzinfo=UTC)
    assert logs[0]["data"]["message"] == "POOL at 100%_capacity"
    assert [row["id"] for row in tools.read_metrics("checkout_error_rate")] == [metric_id]
    assert [row["id"] for row in tools.list_deploys()] == [target_deploy, deploy]
    assert tools.list_deploys(service="inventory") == []
    assert len(tools.search_logs(limit=2)) == 2
    assert len(tools.read_metrics(limit=1)) == 1
    assert tools.search_logs("missing") == []
    assert all(row["run_id"] == 1 for row in tools.search_logs())
    assert target.received == []
    with sessions() as db:
        assert db.scalars(select(Action)).first() is None


def test_agents_find_lines_with_any_of_their_words(sessions: sessionmaker[Session]) -> None:
    """Runs 30 and 31: an agent's "checkout error OR timeout" matched nothing as a phrase."""
    tools = ResponderTools(1, ApprovalGate(FakeTargetClient()), sessions)
    pool = save(log("orders: QueuePool limit reached", level="error"))
    calls = save(log("error calling orders /orders", level="error"), service="storefront")
    save(log("checkout ok", level="info"))
    query = "QueuePool OR calling AND timeout"
    assert tools.search_logs(query) == []  # the runbook's exact-phrase default
    found = tools.search_logs(query, match="any")
    assert {row["id"] for row in found} == {pool, calls}
    assert [row["id"] for row in tools.search_logs(query, match="any", service="orders")] == [pool]
    assert len(tools.search_logs("or and a", match="any")) == 3  # nothing to match: every line
    assert search_terms("Checkout ERROR OR exception; a db/pool") == [
        "checkout",
        "error",
        "exception",
        "db/pool",
    ]


def test_invalid_read_arguments_are_rejected(sessions: sessionmaker[Session]) -> None:
    tools = ResponderTools(1, ApprovalGate(FakeTargetClient()), sessions)
    for limit in (0, 501, True):
        with pytest.raises(ValidationError):
            tools.search_logs(limit=limit)
    with pytest.raises(ValidationError):
        tools.search_logs(service="database")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        tools.read_metrics("unknown")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        tools.search_logs(level="critical")  # type: ignore[arg-type]


def test_proposals_wait_for_gate_approval_and_keep_evidence(
    sessions: sessionmaker[Session],
) -> None:
    target = FakeTargetClient()
    gate = ApprovalGate(target)
    tools = ResponderTools(1, gate, sessions)
    evidence = save(log("Database pool exhausted"))
    other = save(log("Other run"), run_id=2)
    for invalid in (other, 999999):
        with pytest.raises(ValueError, match="Citations"):
            tools.propose_action(RiskyFix(), cited_event_ids=[evidence, invalid])
    with sessions() as db:
        assert db.scalars(select(Action)).first() is None

    result = tools.propose_action(
        RiskyFix(service="orders"), reasoning="The pool is exhausted", cited_event_ids=[evidence]
    )
    assert result["status"] == "pending" and target.received == []
    with sessions() as db:
        action = db.get(Action, result["id"])
        assert action is not None and action.origin is ActionOrigin.agent
        assert action.reasoning == "The pool is exhausted"
        assert action.cited_event_ids == [evidence]
        assert db.scalars(select(Decision)).first() is None
    with sessions.begin() as db:
        gate.decide(db, result["id"], Verdict.approve, "owner")
    assert target.received == [(RiskyFix.name, {"service": "orders"})]


def test_gate_controls_execution_failure_and_run_admission(sessions: sessionmaker[Session]) -> None:
    target = FakeTargetClient()
    gate = ApprovalGate(target)
    tools = ResponderTools(1, gate, sessions)
    assert tools.propose_action(LowRiskFix())["status"] == "executed"
    target.fail_with = TargetError("Target unavailable")
    failed = tools.propose_action(LowRiskFix())
    assert failed["status"] == "failed"
    with sessions() as db:
        action = db.get(Action, failed["id"])
        assert action is not None and action.status is ActionStatus.failed
    gate.require_reservation = True
    with pytest.raises(RunNotAcceptingActionsError):
        tools.propose_action(RiskyFix())
    gate.require_reservation = False
    with sessions.begin() as db:
        run = db.get(Run, 1)
        assert run is not None
        run.status = RunStatus.stopped
    with pytest.raises(RunNotAcceptingActionsError):
        tools.propose_action(RiskyFix())
    assert target.commands == [LowRiskFix.name]


def test_proposal_outcome_reports_the_decision_and_reason(sessions: sessionmaker[Session]) -> None:
    gate = ApprovalGate(FakeTargetClient())
    tools = ResponderTools(1, gate, sessions)
    evidence = save(log("Database pool exhausted"))
    action = tools.propose_action(RiskyFix(), reasoning="Pool", cited_event_ids=[evidence])
    assert tools.proposal_outcome(action["id"]) == {
        "status": "pending",
        "verdict": None,
        "reason": None,
    }
    with sessions.begin() as db:
        gate.decide(db, action["id"], Verdict.deny, "owner", reason="The pool looks fine")
    assert tools.proposal_outcome(action["id"]) == {
        "status": "denied",
        "verdict": "deny",
        "reason": "The pool looks fine",
    }
    with pytest.raises(ValueError, match="Unknown action"):  # another run's tools can't see it
        ResponderTools(2, gate, sessions).proposal_outcome(action["id"])


def test_a_proposal_past_its_deadline_reads_as_timed_out(
    sessions: sessionmaker[Session],
) -> None:
    """No background timer: the waiting agents' read denies an overdue proposal (FR-30)."""

    class Clock:
        time = datetime.now(UTC)

        def now(self) -> datetime:
            return self.time

    clock = Clock()
    gate = ApprovalGate(FakeTargetClient(), clock=clock, timeout=timedelta(seconds=20))
    tools = ResponderTools(1, gate, sessions)
    evidence = save(log("Database pool exhausted"))
    action = tools.propose_action(RiskyFix(), reasoning="Pool", cited_event_ids=[evidence])
    clock.time += timedelta(seconds=19)
    assert tools.proposal_outcome(action["id"])["status"] == "pending"
    clock.time += timedelta(seconds=5)
    assert tools.proposal_outcome(action["id"]) == {
        "status": "denied",
        "verdict": "timeout",
        "reason": None,
    }
    with sessions() as db:
        decision = db.scalars(select(Decision).where(Decision.action_id == action["id"])).one()
        # Stamped at the deadline, not when it was noticed.
        assert decision.decided_at is not None and decision.shown_at is not None
        assert decision.decided_at - decision.shown_at == timedelta(seconds=20)


def test_service_overview_shows_ranges_restarts_and_repeated_errors(
    sessions: sessionmaker[Session],
) -> None:
    """A crash loop in one read: memory climbs past its threshold, falls back (a restart) and
    climbs again, and the same error repeats. Newest-10 reads can't show either."""
    tools = ResponderTools(1, ApprovalGate(FakeTargetClient()), sessions)
    memory = [
        save({"kind": "metric", "name": "memory_mb", "value": v}, service="inventory")
        for v in (120, 180, 230, 90, 150)
    ]
    oom = [save(log("out of memory", level="error"), service="inventory") for _ in range(3)]
    save(log("slow response on /catalog", level="warning"), service="inventory")
    save(log("request handled"), service="inventory")
    save(log("timeout calling inventory", level="error"))  # orders
    save({"kind": "metric", "name": "memory_mb", "value": 999}, run_id=2, service="inventory")
    with sessions.begin() as db:
        start = datetime(2026, 1, 1, tzinfo=UTC)
        for row in db.scalars(select(Telemetry).order_by(Telemetry.id)):
            row.recorded_at = start + timedelta(seconds=row.id)
            if row.data.get("name") == "memory_mb":
                row.alert_threshold = 200

    overview = tools.service_overview()
    by_service = {s["service"]: s for s in overview["services"]}
    assert set(by_service) == {"inventory", "orders"}  # nothing from run 2
    inventory = by_service["inventory"]
    [mem] = inventory["metrics"]
    assert {k: mem[k] for k in ("first", "min", "max", "latest", "threshold")} == {
        "first": 120,
        "min": 90,
        "max": 230,
        "latest": 150,
        "threshold": 200,
    }
    assert (mem["samples"], mem["above_threshold"], mem["sharp_drops"]) == (5, 1, 1)
    assert (mem["peak_id"], mem["latest_id"]) == (memory[2], memory[4])
    assert inventory["logs"] == {"error": 3, "warning": 1, "info": 1}
    assert inventory["top_messages"][0] == {
        "level": "error",
        "message": "out of memory",
        "count": 3,
        "latest_id": oom[-1],
    }
    # The numbers come with the events behind them, so agents can cite them.
    cited = {event["id"] for event in overview["events"]}
    assert {memory[2], memory[4], oom[-1]} <= cited
    assert all(event["run_id"] == 1 for event in overview["events"])
    assert [s["service"] for s in tools.service_overview(service="orders")["services"]] == [
        "orders"
    ]
