# Proves the answer key never appears in any API response or SSE event
# while a run is active, by driving a real run through every endpoint that
# could plausibly leak it and grepping every raw response body for the
# scenario's secret text.

import asyncio
import os
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from threading import Event
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema

from app.api import events_sse
from app.api.auth import current_user_id
from app.bus.events import AlertEvent
from app.commands.base import Command
from app.db.models import (
    ActionOrigin,
    ActionRisk,
    Base,
    RefereeRecord,
    Responder,
    ScenarioSpec,
    User,
)
from app.db.session import get_db
from app.gate.approval_gate import ApprovalGate
from app.main import app
from app.runner import run_lock, runner
from app.scenarios.curated import import_curated
from app.target.fake import FakeTargetClient

SECRET_TRUE_CAUSE = "The Orders database pool has only one connection."
SECRET_CORRECT_FIX = "revert_orders_db_config"


@pytest.fixture
def database(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[sessionmaker[Session], int]]:
    url = os.environ.get("RUNNER_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set RUNNER_TEST_DATABASE_URL to run the PostgreSQL secrecy test.")
    schema = f"secrecy_{uuid4().hex}"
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
            spec = db.get(ScenarioSpec, spec_id)
            assert spec is not None
            # If these ever fail, the constants above are stale, not the test.
            assert spec.answer_key["true_cause"] == SECRET_TRUE_CAUSE
            assert spec.answer_key["correct_fix"] == SECRET_CORRECT_FIX
        monkeypatch.setattr(run_lock, "SessionLocal", sessions)
        monkeypatch.setattr(runner, "SessionLocal", sessions)
        monkeypatch.setattr(events_sse, "SessionLocal", sessions)

        def override_db() -> Iterator[Session]:
            with sessions() as db:
                yield db

        app.dependency_overrides[get_db] = override_db
        try:
            yield sessions, spec_id
        finally:
            app.dependency_overrides.pop(get_db, None)
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.execute(DropSchema(schema, cascade=True, if_exists=True))
        admin.dispose()


# A deliberately different command name from the spec's real correct_fix, so
# nothing legitimate ever needs to echo the secret command name back.
class ProbeAction(Command):
    name = "probe_action"
    risk = ActionRisk.high


class Adapters:
    """Keeps the run parked mid-flight (one pending decision, responder
    blocked) so the test has a window to probe every endpoint while the run
    is still genuinely active, not just at its start or end."""

    def __init__(self) -> None:
        self.target = FakeTargetClient()
        self.gate = ApprovalGate(self.target)
        self.responded = Event()
        self.action_id: int | None = None

    async def start(self, run_id: int) -> None:
        app.state.telemetry.bus.publish(
            AlertEvent(
                run_id=run_id,
                service="orders",
                telemetry_id=1,
                metric="checkout_error_rate",
                value=0.1,
                threshold=0.05,
                recorded_at=datetime.now(UTC),
            )
        )

    async def stop(self, run_id: int) -> None:
        pass

    async def respond(self, run_id: int) -> None:
        with run_lock.SessionLocal.begin() as db:
            action = self.gate.submit(db, run_id, ProbeAction(), ActionOrigin.agent)
            self.action_id = action.id
        self.responded.set()
        await asyncio.Future()  # cancelled when the run is stopped

    async def recovered(self, run_id: int) -> bool:
        return False

    async def quiesce(self, run_id: int) -> bool:
        return True

    async def restore(self, run_id: int, owner: str) -> bool:
        with run_lock.SessionLocal.begin() as db:
            record = db.get(RefereeRecord, run_id)
            if record is not None:
                record.baseline_verified_at = datetime.now(UTC)
        return True

    async def grade(self, run_id: int) -> bool:
        return True

    async def verify_reset(self, run_id: int | None) -> bool:
        return True

    def services(self) -> runner.RunnerServices:
        return runner.RunnerServices(self.gate, self, {Responder.single: self.respond}, self)


def wait_phase(client: TestClient, run_id: int, phase: str) -> None:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if client.get(f"/runs/{run_id}").json()["phase"] == phase:
            return
        time.sleep(0.02)
    pytest.fail(f"Run did not reach phase {phase}")


def test_answer_key_never_appears_before_the_run_ends(
    database: tuple[sessionmaker[Session], int], monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions, spec_id = database
    adapters = Adapters()
    monkeypatch.setattr(app.state, "runner_services", adapters.services(), raising=False)
    app.dependency_overrides[current_user_id] = lambda: "owner"
    captured: list[Response] = []

    try:
        with TestClient(app) as client:
            captured.append(client.get("/scenarios"))

            start_body = {
                "spec_id": spec_id,
                "responder": "single",
                "seed": 0,
                "mode": "training",
                "approval_policy": "manual",
            }
            start_response = client.post("/runs", json=start_body)
            captured.append(start_response)
            assert start_response.status_code == 201
            run_id = start_response.json()["id"]

            captured.append(client.get(f"/runs/{run_id}"))
            captured.append(client.get("/runs/active"))

            # Mid-run: an alert fired, the responder proposed an action, and a
            # decision is pending. This is the most sensitive window.
            assert adapters.responded.wait(5)
            captured.append(client.get(f"/runs/{run_id}"))
            assert adapters.action_id is not None
            # Every other endpoint the console and Launcher call while a run is live.
            captured.append(client.get(f"/runs/{run_id}/progress"))
            captured.append(client.get(f"/actions?run_id={run_id}"))
            captured.append(client.get("/runs/responders"))
            captured.append(client.get("/runs"))
            captured.append(client.post(f"/runs/{run_id}/diagnosis", json={"text": "My guess."}))
            # The Debrief's report and the postmortem are refused until the run ends.
            too_early = [
                client.get(f"/runs/{run_id}/report"),
                client.get(f"/runs/{run_id}/postmortem"),
            ]
            assert all(response.status_code in (404, 409) for response in too_early)
            captured.extend(too_early)
            decision_response = client.post(
                f"/actions/{adapters.action_id}/decision", json={"verdict": "deny"}
            )
            captured.append(decision_response)
            assert decision_response.status_code == 200

            captured.append(client.post(f"/runs/{run_id}/stop"))
            wait_phase(client, run_id, "stopped")
            captured.append(client.get(f"/runs/{run_id}"))

            # The full SSE event log, replayed from the start of the run.
            stream = client.get(f"/runs/{run_id}/events")
            assert stream.status_code == 200
            assert "event: gate" in stream.text  # the replay isn't empty
            captured.append(stream)
    finally:
        app.dependency_overrides.pop(current_user_id, None)

    with sessions() as db:
        record = db.get(RefereeRecord, run_id)
        assert record is not None
        assert record.answer_key["true_cause"] == SECRET_TRUE_CAUSE

    haystack = "\n".join(response.text for response in captured)
    assert SECRET_TRUE_CAUSE not in haystack
    assert SECRET_CORRECT_FIX not in haystack
    for field in ("answer_key", "true_cause", "correct_fix", "decoy_explanations"):
        assert field not in haystack
    # An error page or an empty reply would pass the checks above, so every capture must have
    # succeeded (the two refused-until-the-end reads are the only exceptions).
    failed = [
        (r.request.url.path, r.status_code)
        for r in captured
        if r.status_code >= 400 and not r.request.url.path.endswith(("/report", "/postmortem"))
    ]
    assert failed == []
