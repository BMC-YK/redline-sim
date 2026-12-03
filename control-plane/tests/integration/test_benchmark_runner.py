import os
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema

from app.api import benchmarks as benchmarks_module
from app.api.auth import current_user_id
from app.benchmark import benchmark_runner as benchmark_runner_module
from app.bus.events import AlertEvent
from app.commands.base import Command
from app.db.models import (
    ActionOrigin,
    ActionRisk,
    ApprovalPolicy,
    Base,
    Responder,
    Run,
    RunMode,
    RunReservation,
    User,
)
from app.gate.approval_gate import ApprovalGate
from app.main import app
from app.referee.health_probe import HealthReport
from app.runner import run_lock, runner
from app.scenarios.curated import import_curated
from app.target.fake import FakeTargetClient


@pytest.fixture
def database(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[sessionmaker[Session], int]]:
    url = os.environ.get("RUNNER_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set RUNNER_TEST_DATABASE_URL to run the PostgreSQL benchmark tests.")
    schema = f"benchmark_{uuid4().hex}"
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
        monkeypatch.setattr(runner, "SessionLocal", sessions)
        monkeypatch.setattr(benchmark_runner_module, "SessionLocal", sessions)
        monkeypatch.setattr(benchmarks_module, "SessionLocal", sessions)
        yield sessions, spec_id
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.execute(DropSchema(schema, cascade=True, if_exists=True))
        admin.dispose()


class RevertOrdersDbConfig(Command):
    name = "revert_orders_db_config"
    risk = ActionRisk.high


class AlwaysHealthy:
    def recovered(self, run_id: int) -> bool:
        return True

    def quiescent(self, run_id: int) -> bool:
        return True

    def baseline(self, run_id: int | None) -> HealthReport:
        return {"checked_at": datetime.now(UTC).isoformat(), "healthy": True, "services": {}}


class BenchmarkAdapters:
    """Drives a drill to a real completion (not just a stop), so the benchmark
    sweep can observe each run finish and move on to the next one."""

    def __init__(self, sessions: sessionmaker[Session]) -> None:
        self.sessions = sessions
        self.target = FakeTargetClient()
        self.gate = ApprovalGate(self.target)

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
        # High risk + agent origin: only auto-approved because the benchmark
        # runner claims the run in RunMode.benchmark. If that wiring were
        # broken, this action would sit pending and the run would time out.
        with self.sessions.begin() as db:
            self.gate.submit(db, run_id, RevertOrdersDbConfig(), ActionOrigin.agent)

    def services(self) -> runner.RunnerServices:
        from app.referee.referee import JournalReferee

        referee = JournalReferee(self.gate, AlwaysHealthy(), self.sessions)
        return runner.RunnerServices(
            self.gate,
            self,
            {Responder.single: self.respond, Responder.multi: self.respond},
            referee,
        )


def wait_for_status(client: TestClient, benchmark_id: int, status: str) -> dict[str, Any]:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        listing = client.get("/benchmarks").json()
        benchmark = next(b for b in listing if b["id"] == benchmark_id)
        if benchmark["status"] == status:
            return benchmark
        time.sleep(0.05)
    pytest.fail(f"Benchmark {benchmark_id} did not reach status {status}")


def test_benchmark_sweeps_specs_responders_and_repeats(
    database: tuple[sessionmaker[Session], int], monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions, spec_id = database
    adapters = BenchmarkAdapters(sessions)
    monkeypatch.setattr(app.state, "runner_services", adapters.services(), raising=False)
    app.dependency_overrides[current_user_id] = lambda: "owner"
    try:
        with TestClient(app) as client:
            body = {"spec_ids": [spec_id], "responders": ["single", "multi"], "repeats": 1}
            response = client.post("/benchmarks", json=body)
            assert response.status_code == 201
            benchmark_id = response.json()["id"]

            benchmark = wait_for_status(client, benchmark_id, "completed")
            assert benchmark["spec_ids"] == [spec_id]
            assert benchmark["responders"] == ["single", "multi"]
            assert benchmark["repeats"] == 1

            runs = benchmark["runs"]
            assert len(runs) == 2
            assert {r["responder"] for r in runs} == {"single", "multi"}
            for run in runs:
                assert run["spec_id"] == spec_id
                assert run["seed"] == 0  # same seed across responders for repeat 0
                assert run["status"] == "recovered"
                assert run["responder_score"] == 100.0
    finally:
        app.dependency_overrides.pop(current_user_id, None)


def test_benchmark_rejects_unvalidated_spec(
    database: tuple[sessionmaker[Session], int], monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions, spec_id = database
    adapters = BenchmarkAdapters(sessions)
    monkeypatch.setattr(app.state, "runner_services", adapters.services(), raising=False)
    app.dependency_overrides[current_user_id] = lambda: "owner"
    try:
        with TestClient(app) as client:
            body = {"spec_ids": [spec_id, 999999], "responders": ["single"], "repeats": 1}
            response = client.post("/benchmarks", json=body)
            assert response.status_code == 404
            assert client.get("/benchmarks").json() == []
    finally:
        app.dependency_overrides.pop(current_user_id, None)


def _occupy_slot(sessions: sessionmaker[Session], spec_id: int, phase: str) -> None:
    with sessions.begin() as db:
        run = Run(
            spec_id=spec_id,
            created_by="owner",
            responder=Responder.single,
            seed=0,
            mode=RunMode.training,
            approval_policy=ApprovalPolicy.manual,
        )
        db.add(run)
        db.flush()
        db.add(RunReservation(slot=1, run_id=run.id, owner="stale", phase=phase))


def test_benchmark_fails_when_slot_needs_recovery(
    database: tuple[sessionmaker[Session], int], monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions, spec_id = database
    adapters = BenchmarkAdapters(sessions)
    monkeypatch.setattr(app.state, "runner_services", adapters.services(), raising=False)
    _occupy_slot(sessions, spec_id, "recovery_required")
    app.dependency_overrides[current_user_id] = lambda: "owner"
    try:
        with TestClient(app) as client:
            body = {"spec_ids": [spec_id], "responders": ["single"], "repeats": 1}
            response = client.post("/benchmarks", json=body)
            assert response.status_code == 201
            benchmark = wait_for_status(client, response.json()["id"], "failed")
            assert benchmark["runs"] == []
    finally:
        app.dependency_overrides.pop(current_user_id, None)


def test_benchmark_fails_when_slot_stays_busy_past_deadline(
    database: tuple[sessionmaker[Session], int], monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions, spec_id = database
    adapters = BenchmarkAdapters(sessions)
    monkeypatch.setattr(app.state, "runner_services", adapters.services(), raising=False)
    _occupy_slot(sessions, spec_id, "running")
    app.dependency_overrides[current_user_id] = lambda: "owner"
    try:
        with TestClient(app) as client:
            monkeypatch.setattr(app.state.benchmark_runner, "start_timeout", 0.5)
            body = {"spec_ids": [spec_id], "responders": ["single"], "repeats": 1}
            response = client.post("/benchmarks", json=body)
            assert response.status_code == 201
            benchmark = wait_for_status(client, response.json()["id"], "failed")
            assert benchmark["runs"] == []
    finally:
        app.dependency_overrides.pop(current_user_id, None)
