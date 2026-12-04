import asyncio
import json
import os
from collections.abc import Iterator
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema

from app.api import events_sse, ingest
from app.api.auth import current_user_id
from app.db.models import (
    Action,
    ActionOrigin,
    ActionRisk,
    ActionStatus,
    AgentStep,
    ApprovalPolicy,
    Base,
    Decision,
    Difficulty,
    Responder,
    Run,
    RunMode,
    RunStatus,
    ScenarioSpec,
    SpecSource,
    Telemetry,
    User,
    Verdict,
)
from app.main import app


@pytest.fixture
def database(monkeypatch: pytest.MonkeyPatch) -> Iterator[sessionmaker[Session]]:
    url = os.environ.get("TELEMETRY_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TELEMETRY_TEST_DATABASE_URL to run the Postgres telemetry tests.")
    schema = f"telemetry_{uuid4().hex}"
    admin = create_engine(url)
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    try:
        with admin.begin() as connection:
            connection.execute(CreateSchema(schema))
        Base.metadata.create_all(engine)
        sessions = sessionmaker(engine)
        with sessions.begin() as db:
            db.add(User(id="owner", email="owner@example.invalid"))
            spec = ScenarioSpec(
                title="Test",
                difficulty=Difficulty.easy,
                learning_goal="Check ingest",
                fault={},
                alert_text="Alert",
                answer_key={},
                source=SpecSource.curated,
            )
            db.add(spec)
            db.flush()
            for run_id, state in [(1, RunStatus.running), (2, RunStatus.stopped)]:
                db.add(
                    Run(
                        id=run_id,
                        spec_id=spec.id,
                        created_by="owner",
                        responder=Responder.single,
                        mode=RunMode.training,
                        approval_policy=ApprovalPolicy.manual,
                        seed=10,
                        status=state,
                    )
                )
        monkeypatch.setattr(ingest, "SessionLocal", sessions)
        monkeypatch.setattr(events_sse, "SessionLocal", sessions)
        yield sessions
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.execute(DropSchema(schema, cascade=True, if_exists=True))
        admin.dispose()


def test_ingest_auth_validation_and_persistence(
    database: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    credential = uuid4().hex
    monkeypatch.setenv("TELEMETRY_SERVICE_TOKEN", credential)
    authorization = {"Authorization": f"Bearer {credential}"}
    metric = {"kind": "metric", "name": "checkout_error_rate", "value": 0.1}
    body = {"run_id": 1, "service": "orders", "data": metric}

    with TestClient(app) as client:
        assert client.post("/ingest", content="invalid").status_code == 401
        assert (
            client.post("/ingest", headers=authorization, content=b"x" * 17000).status_code == 413
        )
        invalid = {**body, "data": {**metric, "value": 1.1}}
        assert client.post("/ingest", headers=authorization, json=invalid).status_code == 422
        assert (
            client.post("/ingest", headers=authorization, json={**body, "run_id": 99}).status_code
            == 404
        )
        assert (
            client.post("/ingest", headers=authorization, json={**body, "run_id": 2}).status_code
            == 409
        )
        assert client.post("/ingest", headers=authorization, json=body).status_code == 204
        assert client.get("/runs/1/events").status_code == 401
        app.dependency_overrides[current_user_id] = lambda: "different-user"
        try:
            assert client.get("/runs/1/events", headers=authorization).status_code == 404
        finally:
            app.dependency_overrides.pop(current_user_id)
        app.dependency_overrides[current_user_id] = lambda: "owner"
        try:
            assert "event: run-ended" in client.get("/runs/2/events").text
        finally:
            app.dependency_overrides.pop(current_user_id)
    with database() as db:
        row = db.scalars(select(Telemetry)).one()
        assert row.run_id == 1
        assert row.data == {"name": "checkout_error_rate", "value": 0.1}


def test_ordered_dispatch_and_no_event_for_rejected_write(
    database: sessionmaker[Session],
) -> None:
    async def verify() -> None:
        runtime = ingest.TelemetryRuntime()
        payload = {
            "run_id": 1,
            "service": "orders",
            "data": {"kind": "metric", "name": "checkout_error_rate", "value": 0.1},
        }
        sample = ingest.IngestPayload.model_validate(payload)
        with runtime.bus.subscribe(1) as queue, runtime.bus.subscribe(2) as stopped:
            await asyncio.gather(runtime.ingest(sample), runtime.ingest(sample))
            first = queue.get_nowait()
            alert = queue.get_nowait()
            second = queue.get_nowait()
            assert first is not None and first.type == "telemetry"
            assert alert is not None and alert.type == "alert" and alert.telemetry_id == first.id
            assert second is not None and second.type == "telemetry" and second.id > first.id
            with database() as db:
                assert db.get(Telemetry, first.id) is not None
            with pytest.raises(HTTPException, match="Run is no longer active"):
                await runtime.ingest(ingest.IngestPayload.model_validate({**payload, "run_id": 2}))
            assert queue.empty() and stopped.empty()

    asyncio.run(verify())


def test_failed_commit_does_not_publish(database: sessionmaker[Session]) -> None:
    def reject_commit(session: Session) -> None:
        raise SQLAlchemyError("test commit failure")

    async def verify() -> None:
        runtime = ingest.TelemetryRuntime()
        payload = ingest.IngestPayload.model_validate(
            {
                "run_id": 1,
                "service": "orders",
                "data": {"kind": "metric", "name": "checkout_error_rate", "value": 0.1},
            }
        )
        with runtime.bus.subscribe(1) as queue:
            with pytest.raises(SQLAlchemyError, match="test commit failure"):
                await runtime.ingest(payload)
            assert queue.empty()
        with database() as db:
            assert db.scalars(select(Telemetry)).first() is None

    event.listen(database, "before_commit", reject_commit)
    try:
        asyncio.run(verify())
    finally:
        event.remove(database, "before_commit", reject_commit)


def test_reconnect_replays_alert_after_its_sample_without_duplicates(
    database: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(events_sse, "REPLAY_BATCH_SIZE", 2)
    credential = uuid4().hex
    monkeypatch.setenv("TELEMETRY_SERVICE_TOKEN", credential)
    headers = {"Authorization": f"Bearer {credential}"}
    sample = {"kind": "metric", "name": "checkout_error_rate"}
    with TestClient(app) as client:
        for value in (0.1, 0.2, 0.04, 0.11):
            response = client.post(
                "/ingest",
                headers=headers,
                json={"run_id": 1, "service": "orders", "data": {**sample, "value": value}},
            )
            assert response.status_code == 204
    with database.begin() as db:
        ids = list(db.scalars(select(Telemetry.id).order_by(Telemetry.id)))
        run = db.get(Run, 1)
        assert run is not None
        run.status = RunStatus.stopped

    # A new runtime has no volatile bus state from the original requests.
    app.dependency_overrides[current_user_id] = lambda: "owner"
    try:
        with TestClient(app) as client:
            response = client.get("/runs/1/events", headers={"Last-Event-ID": f"1:{ids[0]}:0"})
            assert response.status_code == 200
            # The three-part ID from before agent and gate events were streamed still resumes.
            assert [line for line in response.text.splitlines() if line.startswith("id:")] == [
                f"id: 1:{ids[0]}:1:0:0:0",
                f"id: 1:{ids[1]}:0:0:0:0",
                f"id: 1:{ids[2]}:0:0:0:0",
                f"id: 1:{ids[3]}:0:0:0:0",
                f"id: 1:{ids[3]}:1:0:0:0",
            ]
            assert response.text.count("event: alert") == 2
            assert response.text.endswith("event: run-ended\ndata: {}\n\n")
            assert (
                client.get("/runs/1/events", headers={"Last-Event-ID": f"2:{ids[0]}:0"}).status_code
                == 400
            )
            assert (
                client.get("/runs/1/events", headers={"Last-Event-ID": f"1:{ids[1]}:1"}).status_code
                == 400
            )
    finally:
        app.dependency_overrides.pop(current_user_id)


def test_memory_above_the_threshold_raises_an_alert(database: sessionmaker[Session]) -> None:
    """F3's memory leak alerts on its own, before crashes push the error rate up (FR-05)."""

    async def verify() -> None:
        runtime = ingest.TelemetryRuntime()

        def memory(value: float) -> ingest.IngestPayload:
            return ingest.IngestPayload.model_validate(
                {
                    "run_id": 1,
                    "service": "inventory",
                    "data": {"kind": "metric", "name": "memory_mb", "value": value},
                }
            )

        with runtime.bus.subscribe(1) as queue:
            await runtime.ingest(memory(95.0))  # normal
            await runtime.ingest(memory(214.0))  # leaking
            events = [queue.get_nowait() for _ in range(queue.qsize())]
        alerts = [e for e in events if e is not None and e.type == "alert"]
        assert len(alerts) == 1
        assert (alerts[0].service, alerts[0].metric, alerts[0].threshold) == (
            "inventory",
            "memory_mb",
            200.0,
        )

    asyncio.run(verify())


@pytest.mark.parametrize("value", ["0", "-5", "nan"])
def test_an_invalid_memory_threshold_is_rejected(
    value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MEMORY_THRESHOLD_MB", value)
    with pytest.raises(ValueError, match="memory alert threshold"):
        ingest.TelemetryRuntime()


def test_stream_sends_agent_steps_and_gate_events_but_never_scenario_commands(
    database: sessionmaker[Session],
) -> None:
    now = datetime.now(UTC)
    with database.begin() as db:
        db.add(
            AgentStep(
                run_id=2,
                step_number=1,
                agent="single_agent",
                tool="search_logs",
                args={"phase": "tool_requested", "state": {"secret": "conversation"}},
                result_summary="query='pool' service=orders",
            )
        )
        injected = Action(
            run_id=2,
            command="inject_fault",
            origin=ActionOrigin.system,
            risk=ActionRisk.high,
            status=ActionStatus.executed,
        )
        proposed = Action(
            run_id=2,
            command="revert_orders_db_config",
            origin=ActionOrigin.agent,
            risk=ActionRisk.high,
            reasoning="Pool exhaustion",
            status=ActionStatus.denied,
        )
        db.add_all([injected, proposed])
        db.flush()
        db.add(
            Decision(
                action_id=proposed.id,
                run_id=2,
                created_by="owner",
                verdict=Verdict.deny,
                reason="Check the decoy first",
                shown_at=now,
                decided_at=now,
                correct=False,
            )
        )
        proposed_id = proposed.id

    app.dependency_overrides[current_user_id] = lambda: "owner"
    try:
        with TestClient(app) as client:
            text = client.get("/runs/2/events").text
    finally:
        app.dependency_overrides.pop(current_user_id)

    frames = [frame for frame in text.split("\n\n") if frame.startswith("id:")]
    kinds = [frame.splitlines()[1] for frame in frames]
    assert kinds == ["event: agent-step", "event: gate", "event: gate"]
    step, proposal, decision = (json.loads(frame.splitlines()[2][6:]) for frame in frames)
    assert step["summary"] == "query='pool' service=orders" and step["phase"] == "tool_requested"
    assert proposal["stage"] == "proposed" and proposal["action_id"] == proposed_id
    assert decision["stage"] == "deny" and decision["reason"] == "Check the decoy first"
    # Scenario commands name the fault, and grading is answer-key data (FR-13).
    assert "inject_fault" not in text and "correct" not in text and "conversation" not in text
    # The last ID carries every source's position, so a reconnect resumes after all three.
    assert frames[-1].splitlines()[0].startswith("id: 2:0:0:")
