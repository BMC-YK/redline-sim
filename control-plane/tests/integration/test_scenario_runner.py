import asyncio
import os
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from threading import Event
from typing import Any
from uuid import uuid4

import pytest
from fastapi import Response
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema

from app import main as app_main
from app.api import auth
from app.api.auth import current_user_id
from app.api.run_progress import progress
from app.bus.events import AlertEvent, Metric, TelemetryEvent
from app.commands.remediations import RevertOrdersDbConfig
from app.db.models import (
    Action,
    ActionOrigin,
    ActionStatus,
    ApprovalPolicy,
    Base,
    Decision,
    RefereeRecord,
    Responder,
    Run,
    RunMode,
    Telemetry,
    TelemetryKind,
    User,
    Verdict,
)
from app.gate.approval_gate import ApprovalGate
from app.main import app
from app.runner import run_lock, runner, runtime
from app.scenarios.curated import import_curated
from app.target.fake import FakeTargetClient


@pytest.fixture
def database(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[sessionmaker[Session], int]]:
    url = os.environ.get("RUNNER_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set RUNNER_TEST_DATABASE_URL to run the PostgreSQL runner tests.")
    schema = f"runner_{uuid4().hex}"
    admin = create_engine(url)
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    try:
        with admin.begin() as connection:
            connection.execute(CreateSchema(schema))
        Base.metadata.create_all(engine)
        sessions = sessionmaker(engine, expire_on_commit=False)
        with sessions.begin() as db:
            db.add(User(id="owner", email="owner@example.invalid"))
            db.add(User(id="other", email="other@example.invalid"))
        with sessions() as db:
            spec_id = import_curated(db)["orders-db-pool-v1"]
        monkeypatch.setattr(run_lock, "SessionLocal", sessions)
        monkeypatch.setattr(runner, "SessionLocal", sessions)
        yield sessions, spec_id
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.execute(DropSchema(schema, cascade=True, if_exists=True))
        admin.dispose()


def test_firebase_provisions_one_user_without_merging_different_uids(
    database: tuple[sessionmaker[Session], int], monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions, _ = database
    monkeypatch.setattr(auth, "SessionLocal", sessions)

    def verify(uid: str) -> dict[str, Any]:
        return {
            "uid": uid,
            "email": "new@example.invalid",
            "email_verified": True,
            "name": "New User",
        }

    monkeypatch.setattr(auth, "_verify_token", verify)
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=2) as executor:
        requests = [
            executor.submit(client.get, "/runs/active", headers={"Authorization": "Bearer new"})
            for _ in range(2)
        ]
        assert [request.result().status_code for request in requests] == [200, 200]
        response = client.get("/runs/active", headers={"Authorization": "Bearer different"})
        assert response.status_code == 403

    with sessions() as db:
        user = db.get(User, "new")
        assert user is not None
        assert user.email == "new@example.invalid"
        assert db.get(User, "different") is None


class Adapters:
    def __init__(self, restore_succeeds: bool = True) -> None:
        self.calls: list[str] = []
        self.restore_succeeds = restore_succeeds
        self.target = FakeTargetClient()
        self.respond_started = Event()

    async def start(self, run_id: int) -> None:
        self.calls.append("start traffic")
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
        self.calls.append("stop traffic")

    async def respond(self, run_id: int) -> None:
        self.calls.append("respond")
        self.respond_started.set()
        await asyncio.Future()

    async def recovered(self, run_id: int) -> bool:
        return False

    async def quiesce(self, run_id: int) -> bool:
        self.calls.append("quiesce")
        return True

    async def restore(self, run_id: int, owner: str) -> bool:
        self.calls.append("restore")
        if self.restore_succeeds:
            with run_lock.SessionLocal.begin() as db:
                record = db.get(RefereeRecord, run_id)
                assert record is not None
                record.baseline_verified_at = datetime.now(UTC)
        return self.restore_succeeds

    async def grade(self, run_id: int) -> bool:
        return True

    async def verify_reset(self, run_id: int | None) -> bool:
        return True

    def services(self) -> runner.RunnerServices:
        return runner.RunnerServices(
            ApprovalGate(self.target), self, {Responder.single: self.respond}, self
        )


def wait_phase(client: TestClient, run_id: int, phase: str) -> None:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if client.get(f"/runs/{run_id}").json()["phase"] == phase:
            return
        time.sleep(0.03)
    pytest.fail(f"Run did not reach phase {phase}")


def start_body(spec_id: int) -> dict[str, object]:
    return {
        "spec_id": spec_id,
        "responder": "single",
        "seed": 42,
        "mode": "training",
        "approval_policy": "manual",
    }


def test_stop_restores_and_releases(
    database: tuple[sessionmaker[Session], int], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, spec_id = database
    adapters = Adapters()
    monkeypatch.setattr(app.state, "runner_services", adapters.services(), raising=False)
    app.dependency_overrides[current_user_id] = lambda: "owner"
    try:
        with TestClient(app) as client:
            body = start_body(spec_id)
            assert client.get("/runs/active").json() is None
            with ThreadPoolExecutor(max_workers=2) as executor:
                requests = [executor.submit(client.post, "/runs", json=body) for _ in range(2)]
                responses = [request.result() for request in requests]
            assert sorted(result.status_code for result in responses) == [201, 409]
            result = next(result for result in responses if result.status_code == 201)
            assert result.status_code == 201
            run_id = result.json()["id"]
            wait_phase(client, run_id, "running")
            assert adapters.respond_started.wait(3)
            assert client.post("/runs", json=body).status_code == 409
            assert client.get("/runs/active").json() == {"id": run_id}
            app.dependency_overrides[current_user_id] = lambda: "other"
            assert client.get("/runs/active").json() is None
            assert client.post(f"/runs/{run_id}/stop").status_code == 404
            app.dependency_overrides[current_user_id] = lambda: "owner"
            assert client.post(f"/runs/{run_id}/stop").status_code == 202
            wait_phase(client, run_id, "stopped")
            assert client.get("/runs/active").json() is None
            assert client.post(f"/runs/{run_id}/stop").status_code == 200
            assert adapters.target.commands == ["inject_fault"]
            assert adapters.calls == [
                "start traffic",
                "respond",
                "stop traffic",
                "quiesce",
                "restore",
            ]
            assert client.post("/runs", json=body).status_code == 201
    finally:
        app.dependency_overrides.pop(current_user_id, None)


def test_returned_responder_leaves_pending_approval_open(
    database: tuple[sessionmaker[Session], int], monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions, spec_id = database
    adapters = Adapters()
    gate = ApprovalGate(adapters.target)

    async def propose(run_id: int) -> None:
        with sessions.begin() as db:
            gate.submit(db, run_id, RevertOrdersDbConfig(), ActionOrigin.agent)
        adapters.respond_started.set()

    services = runner.RunnerServices(gate, adapters, {Responder.single: propose}, adapters)
    monkeypatch.setattr(app.state, "runner_services", services, raising=False)
    monkeypatch.setitem(app.dependency_overrides, current_user_id, lambda: "owner")
    with TestClient(app) as client:
        response = client.post("/runs", json=start_body(spec_id))
        assert response.status_code == 201
        run_id = response.json()["id"]
        assert adapters.respond_started.wait(3)
        assert client.get("/runs/active").json() == {"id": run_id}
        with sessions.begin() as db:
            action = db.scalars(
                select(Action).where(Action.run_id == run_id, Action.origin == ActionOrigin.agent)
            ).one()
            assert action.status is ActionStatus.pending
            action.status = ActionStatus.denied
        wait_phase(client, run_id, "unresolved")
        assert client.get("/runs/active").json() is None


def test_an_ignored_approval_times_out_and_ends_the_wait(
    database: tuple[sessionmaker[Session], int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """No background timer (RL-29): the Runner's wait itself denies the overdue proposal."""
    sessions, spec_id = database
    adapters = Adapters()
    gate = ApprovalGate(adapters.target, timeout=timedelta(milliseconds=300))

    async def propose(run_id: int) -> None:
        with sessions.begin() as db:
            gate.submit(db, run_id, RevertOrdersDbConfig(), ActionOrigin.agent)

    services = runner.RunnerServices(gate, adapters, {Responder.single: propose}, adapters)
    monkeypatch.setattr(app.state, "runner_services", services, raising=False)
    monkeypatch.setitem(app.dependency_overrides, current_user_id, lambda: "owner")
    with TestClient(app) as client:
        response = client.post("/runs", json=start_body(spec_id))
        assert response.status_code == 201
        run_id = response.json()["id"]
        wait_phase(client, run_id, "unresolved")
    with sessions() as db:
        action = db.scalars(
            select(Action).where(Action.run_id == run_id, Action.origin == ActionOrigin.agent)
        ).one()
        assert action.status is ActionStatus.denied
        decision = db.scalars(select(Decision).where(Decision.action_id == action.id)).one()
        assert decision.verdict is Verdict.timeout


def test_responders_are_paged_with_the_alert_text_and_first_alert(
    database: tuple[sessionmaker[Session], int], monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions, spec_id = database
    monkeypatch.setattr(runtime, "SessionLocal", sessions)
    run_id, _, _ = run_lock.claim(spec_id, "owner", Responder.single, 0, "worker", 300)
    with sessions() as db:
        run = db.get(Run, run_id)
        assert run is not None
        page = run.spec.alert_text
    assert runtime.incident_text(run_id) == page
    with sessions.begin() as db:
        db.add(
            Telemetry(
                run_id=run_id,
                service="orders",
                kind=TelemetryKind.metric,
                data={"name": "checkout_error_rate", "value": 0.2},
                recorded_at=datetime(2026, 1, 1, tzinfo=UTC),
                alert_threshold=0.05,
            )
        )
    assert runtime.incident_text(run_id) == (
        f"{page} First alert: orders checkout_error_rate = 0.2 (threshold 0.05) "
        "at 2026-01-01T00:00:00+00:00."
    )


def test_shutdown_rejects_new_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app.state, "runner_services", Adapters().services(), raising=False)
    monkeypatch.setitem(app.dependency_overrides, current_user_id, lambda: "owner")
    with TestClient(app) as client:
        assert client.portal is not None
        client.portal.call(app.state.runner.shutdown)
        response = client.post("/runs", json=start_body(1))
        assert response.status_code == 503
        assert response.json()["detail"] == "Runner is shutting down"


def test_shutdown_restores_active_run(
    database: tuple[sessionmaker[Session], int], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, spec_id = database
    adapters = Adapters()
    monkeypatch.setattr(app.state, "runner_services", adapters.services(), raising=False)
    monkeypatch.setitem(app.dependency_overrides, current_user_id, lambda: "owner")
    with TestClient(app) as client:
        response = client.post("/runs", json=start_body(spec_id))
        assert response.status_code == 201
        run_id = response.json()["id"]
        assert adapters.respond_started.wait(3)
    assert adapters.calls[-3:] == ["stop traffic", "quiesce", "restore"]
    with TestClient(app) as client:
        assert client.get(f"/runs/{run_id}").json()["status"] == "stopped"
        assert client.get("/runs/active").json() is None


def test_timeout_and_failed_restore_keep_reservation(
    database: tuple[sessionmaker[Session], int], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, spec_id = database
    adapters = Adapters(restore_succeeds=False)
    monkeypatch.setattr(app.state, "runner_services", adapters.services(), raising=False)
    app.dependency_overrides[current_user_id] = lambda: "owner"
    try:
        with TestClient(app) as client:
            app.state.runner.timeout = 0.05
            result = client.post("/runs", json=start_body(spec_id))
            assert result.status_code == 201
            run_id = result.json()["id"]
            wait_phase(client, run_id, "recovery_required")
            assert client.post("/runs", json=start_body(spec_id)).status_code == 409
            adapters.restore_succeeds = True
            assert client.portal is not None
            assert client.portal.call(app.state.runner.recover, run_id, app.state.runner.owner)
            wait_phase(client, run_id, "timed_out")
    finally:
        app.dependency_overrides.pop(current_user_id, None)


def test_recovery_waits_for_cancelled_cleanup_to_finish(
    database: tuple[sessionmaker[Session], int], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, spec_id = database
    entered = Event()
    released = Event()

    class SlowRestore(Adapters):
        async def restore(self, run_id: int, owner: str) -> bool:
            if not released.is_set():
                entered.set()
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    while not released.is_set():
                        await asyncio.sleep(0.01)
            return await super().restore(run_id, owner)

    monkeypatch.setattr(app.state, "runner_services", SlowRestore().services(), raising=False)
    app.dependency_overrides[current_user_id] = lambda: "owner"
    try:
        with TestClient(app) as client:
            try:
                supervisor = app.state.runner
                supervisor.timeout = 0.05
                supervisor.cleanup_timeout = 0.1
                run_id = client.post("/runs", json=start_body(spec_id)).json()["id"]
                assert entered.wait(3)
                wait_phase(client, run_id, "recovery_required")
                assert client.portal is not None
                assert not client.portal.call(supervisor.recover, run_id, supervisor.owner)
                assert client.post("/runs", json=start_body(spec_id)).status_code == 409
            finally:
                released.set()
    finally:
        app.dependency_overrides.pop(current_user_id, None)


def test_interrupted_start_still_has_a_supervisor(
    database: tuple[sessionmaker[Session], int], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, spec_id = database
    adapters = Adapters()
    monkeypatch.setattr(app.state, "runner_services", adapters.services(), raising=False)
    real_claim = run_lock.claim
    committed = Event()
    release = Event()
    run_ids: list[int] = []

    def delayed_claim(
        ident: int,
        user: str,
        responder: Responder,
        seed: int,
        owner: str,
        timeout: float,
        *,
        mode: RunMode = RunMode.training,
        approval_policy: ApprovalPolicy = ApprovalPolicy.manual,
        benchmark_id: int | None = None,
        tool_calls_cap: int | None = None,
    ) -> tuple[int, int, datetime]:
        value = real_claim(
            ident,
            user,
            responder,
            seed,
            owner,
            timeout,
            mode=mode,
            approval_policy=approval_policy,
            benchmark_id=benchmark_id,
            tool_calls_cap=tool_calls_cap,
        )
        run_ids.append(value[0])
        committed.set()
        if not release.wait(3):
            raise RuntimeError("Test did not release claim")
        return value

    monkeypatch.setattr(run_lock, "claim", delayed_claim)
    app.dependency_overrides[current_user_id] = lambda: "owner"
    try:
        with TestClient(app) as client:

            async def interrupt() -> None:
                request = asyncio.create_task(
                    app.state.runner.start(spec_id, "owner", Responder.single, 42)
                )
                try:
                    assert await asyncio.to_thread(committed.wait, 3)
                    request.cancel()
                    with suppress(asyncio.CancelledError):
                        await request
                finally:
                    release.set()

            assert client.portal is not None
            client.portal.call(interrupt)
            run_id = run_ids[0]
            wait_phase(client, run_id, "running")
            with pytest.raises(run_lock.EnvironmentBusy):
                run_lock.finish(run_id, "stale-owner")
            assert client.post(f"/runs/{run_id}/stop").status_code == 202
            wait_phase(client, run_id, "stopped")
    finally:
        app.dependency_overrides.pop(current_user_id, None)


@pytest.mark.parametrize(
    "responder,expected", [(Responder.single, 10), (Responder.runbook, 10), (Responder.multi, 26)]
)
def test_progress_reads_selected_responder_cap(
    database: tuple[sessionmaker[Session], int], responder: Responder, expected: int
) -> None:
    sessions, spec_id = database
    run_id, _, _ = run_lock.claim(spec_id, "owner", responder, 42, "runner", 300)
    with sessions() as db:
        result = progress(run_id, "owner", db, Response())
        assert result.tool_calls_cap == expected
        assert result.cost_cap_usd is None


@pytest.mark.parametrize("cap", [0, 7, None])
def test_progress_reads_persisted_custom_cap(
    database: tuple[sessionmaker[Session], int], cap: int | None
) -> None:
    sessions, spec_id = database
    run_id, _, _ = run_lock.claim(
        spec_id, "owner", Responder.runbook, 42, "runner", 300, tool_calls_cap=cap
    )
    with sessions() as db:
        assert progress(run_id, "owner", db, Response()).tool_calls_cap == cap


def test_debrief_reveals_report_only_to_owner_after_run(
    database: tuple[sessionmaker[Session], int], monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.db.models import Score
    from app.db.session import get_db
    from app.responders.contracts import ResponderResult

    sessions, spec_id = database
    pause = Event()
    diagnosis = "Orders requests are exhausting the database connection pool."

    async def respond(run_id: int) -> ResponderResult:
        await asyncio.to_thread(pause.wait, 5)
        return ResponderResult(diagnosis, 2, (), "finished")

    class ReportingAdapters(Adapters):
        async def grade(self, run_id: int) -> bool:
            with sessions.begin() as db:
                db.add(Score(run_id=run_id, recovered=False, tool_calls=2, responder_score=0))
            return True

    def override_db() -> Iterator[Session]:
        with sessions() as db:
            yield db

    adapters = ReportingAdapters()
    services = runner.RunnerServices(
        ApprovalGate(adapters.target), adapters, {Responder.single: respond}, adapters
    )
    monkeypatch.setattr(app.state, "runner_services", services, raising=False)
    monkeypatch.setitem(app.dependency_overrides, current_user_id, lambda: "owner")
    monkeypatch.setitem(app.dependency_overrides, get_db, override_db)

    with TestClient(app) as client:
        response = client.post("/runs", json=start_body(spec_id))
        assert response.status_code == 201
        run_id = response.json()["id"]
        path = f"/runs/{run_id}/report"
        try:
            running = client.get(path)
            assert running.status_code == 409
            assert set(running.json()) == {"detail"}
        finally:
            pause.set()

        wait_phase(client, run_id, "unresolved")
        deadline = time.monotonic() + 5
        report = client.get(path)
        while report.json().get("metrics") is None and time.monotonic() < deadline:
            time.sleep(0.03)
            report = client.get(path)
        assert report.status_code == 200
        assert report.headers["cache-control"] == "no-store"
        payload = report.json()
        assert payload["diagnosis"] == diagnosis
        assert payload["answer_key"]["correct_fix"] == "revert_orders_db_config"
        assert payload["metrics"]["tool_calls"] == 2
        assert payload["metrics"]["responder_score"] == 0

        monkeypatch.setitem(app.dependency_overrides, current_user_id, lambda: "other")
        assert client.get(path).json() == {"detail": "Run not found"}
        assert client.get(path).status_code == 404
        monkeypatch.delitem(app.dependency_overrides, current_user_id)
        assert client.get(path).status_code == 401


def test_run_history_filters_only_the_owners_finished_runs(
    database: tuple[sessionmaker[Session], int], monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy import select

    from app.db.models import ApprovalPolicy, Run, RunMode, RunStatus, ScenarioSpec, Score
    from app.db.session import get_db

    sessions, spec_id = database
    finished = datetime.now(UTC)

    with sessions.begin() as db:
        second_spec = db.scalar(
            select(ScenarioSpec.id).where(ScenarioSpec.curated_key == "checkout-latency-v1")
        )
        assert second_spec is not None

        def seed(
            scenario: int, owner: str, responder: Responder, mode: RunMode, status: RunStatus
        ) -> int:
            run = Run(
                spec_id=scenario,
                created_by=owner,
                responder=responder,
                mode=mode,
                approval_policy=ApprovalPolicy.manual,
                status=status,
                started_at=finished,
                ended_at=None if status is RunStatus.running else finished,
                seed=0,
            )
            db.add(run)
            db.flush()
            return run.id

        first = seed(spec_id, "owner", Responder.single, RunMode.training, RunStatus.stopped)
        second = seed(second_spec, "owner", Responder.multi, RunMode.benchmark, RunStatus.recovered)
        seed(spec_id, "owner", Responder.single, RunMode.training, RunStatus.running)
        private = seed(spec_id, "other", Responder.single, RunMode.training, RunStatus.stopped)
        db.add(User(id="unscored-owner", email="unscored@example.invalid"))
        db.flush()
        unscored = seed(
            spec_id, "unscored-owner", Responder.runbook, RunMode.training, RunStatus.recovered
        )
        db.add_all(
            [
                Score(run_id=first, trainee_score=0, time_to_mitigate_s=250),
                Score(run_id=second, responder_score=87.5, time_to_mitigate_s=90),
                Score(run_id=private, trainee_score=100),
            ]
        )

    def override_db() -> Iterator[Session]:
        with sessions() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, override_db)
    monkeypatch.setitem(app.dependency_overrides, current_user_id, lambda: "owner")
    with TestClient(app) as client:
        result = client.get("/runs", params={"limit": 1})
        assert result.status_code == 200
        assert result.headers["cache-control"] == "no-store"
        history = result.json()
        assert [row["id"] for row in history["runs"]] == [second]
        assert {item["id"] for item in history["scenarios"]} == {spec_id, second_spec}
        assert history["has_more"] is True
        assert "answer_key" not in history["runs"][0]
        assert history["runs"][0]["difficulty"] == "hard"
        assert history["runs"][0]["responder_score"] == 87.5
        assert history["runs"][0]["trainee_score"] is None
        assert history["summary"] == {
            "total": 2,
            "training": 1,
            "benchmark": 1,
            "recovered": 1,
            "average_trainee_score": 0,
            "average_mitigation_seconds": 90,
        }
        page_two = client.get("/runs", params={"limit": 1, "offset": 1}).json()
        assert page_two["runs"][0]["id"] == first
        assert page_two["runs"][0]["trainee_score"] == 0
        assert page_two["runs"][0]["responder_score"] is None
        assert page_two["summary"] == history["summary"]

        cases: list[tuple[dict[str, int | str], list[int]]] = [
            ({"spec_id": spec_id}, [first]),
            ({"responder": "multi"}, [second]),
            ({"mode": "benchmark"}, [second]),
            ({"spec_id": spec_id, "responder": "single", "mode": "training"}, [first]),
            ({"responder": "single", "mode": "benchmark"}, []),
        ]
        for filters, expected in cases:
            filtered = client.get("/runs", params=filters)
            assert filtered.status_code == 200
            assert [row["id"] for row in filtered.json()["runs"]] == expected
            assert filtered.json()["summary"] == history["summary"]
        assert client.get("/runs", params={"spec_id": 0}).status_code == 422

        monkeypatch.setitem(app.dependency_overrides, current_user_id, lambda: "other")
        other = client.get("/runs").json()
        assert [row["id"] for row in other["runs"]] == [private]
        assert [item["id"] for item in other["scenarios"]] == [spec_id]
        assert other["summary"]["total"] == 1
        assert other["summary"]["average_trainee_score"] == 100
        assert other["summary"]["average_mitigation_seconds"] is None
        monkeypatch.setitem(app.dependency_overrides, current_user_id, lambda: "unscored-owner")
        ungraded = client.get("/runs").json()
        assert [row["id"] for row in ungraded["runs"]] == [unscored]
        assert ungraded["runs"][0]["trainee_score"] is None
        assert ungraded["summary"]["recovered"] == 1
        assert ungraded["summary"]["average_trainee_score"] is None
        assert ungraded["summary"]["average_mitigation_seconds"] is None
        monkeypatch.setitem(app.dependency_overrides, current_user_id, lambda: "empty-owner")
        empty = client.get("/runs").json()
        assert empty["runs"] == []
        assert empty["summary"]["total"] == 0
        assert empty["summary"]["average_trainee_score"] is None
        monkeypatch.delitem(app.dependency_overrides, current_user_id)
        assert client.get("/runs").status_code == 401


def test_runbook_runs_auto_approve_after_a_healthy_lead_in(
    database: tuple[sessionmaker[Session], int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fault waits for the lead-in, and the runbook's fixes need no human (no card)."""
    sessions, spec_id = database
    adapters = Adapters()
    gate = ApprovalGate(adapters.target)

    async def propose(run_id: int) -> None:
        with sessions.begin() as db:
            gate.submit(db, run_id, RevertOrdersDbConfig(), ActionOrigin.agent)
        adapters.respond_started.set()

    services = runner.RunnerServices(gate, adapters, {Responder.runbook: propose}, adapters)
    monkeypatch.setattr(app.state, "runner_services", services, raising=False)
    monkeypatch.setattr(app_main, "FAULT_LEAD_IN_SECONDS", 0.5)
    monkeypatch.setitem(app.dependency_overrides, current_user_id, lambda: "owner")
    with TestClient(app) as client:
        response = client.post("/runs", json={**start_body(spec_id), "responder": "runbook"})
        assert response.status_code == 201
        run_id = response.json()["id"]
        state = client.get(f"/runs/{run_id}").json()
        assert (state["title"], state["responder"]) == ("Checkout Errors Spike", "runbook")
        assert state["alert_thresholds"]["checkout_error_rate"] == 0.05
        assert adapters.respond_started.wait(5)
        with sessions() as db:
            timing = progress(run_id, "owner", db, Response())
            assert timing.injected_at is not None
            assert timing.injected_at - timing.started_at >= timedelta(seconds=0.5)
            run = db.get(Run, run_id)
            assert run is not None and run.approval_policy is ApprovalPolicy.auto
            action = db.scalars(
                select(Action).where(Action.run_id == run_id, Action.origin == ActionOrigin.agent)
            ).one()
            assert action.status is ActionStatus.executed


class NoisyAdapters(Adapters):
    """Real targets send telemetry every second: over the lead-in that is more than a bus
    queue holds, so the runner subscribes to alerts only. The alert comes after the flood."""

    async def start(self, run_id: int) -> None:
        self.calls.append("start traffic")

        async def flood() -> None:
            bus = app.state.telemetry.bus
            for batch in range(30):
                for index in range(200):
                    bus.publish(
                        TelemetryEvent(
                            run_id=run_id,
                            service="orders",
                            id=batch * 200 + index + 1,
                            recorded_at=datetime.now(UTC),
                            data=Metric(kind="metric", name="request_count", value=15.0),
                        )
                    )
                await asyncio.sleep(0.03)
            await Adapters.start(self, run_id)

        self.flood = asyncio.get_running_loop().create_task(flood())

    async def respond(self, run_id: int) -> None:
        self.calls.append("respond")
        self.respond_started.set()

    async def recovered(self, run_id: int) -> bool:
        return True


def test_a_busy_lead_in_still_reaches_the_responder_and_recovery_settles(
    database: tuple[sessionmaker[Session], int], monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions, spec_id = database
    adapters = NoisyAdapters()
    services = runner.RunnerServices(
        ApprovalGate(adapters.target), adapters, {Responder.runbook: adapters.respond}, adapters
    )
    monkeypatch.setattr(app.state, "runner_services", services, raising=False)
    monkeypatch.setattr(app_main, "FAULT_LEAD_IN_SECONDS", 1.5)
    monkeypatch.setattr(app_main, "RECOVERY_SETTLE_SECONDS", 0.6)
    monkeypatch.setitem(app.dependency_overrides, current_user_id, lambda: "owner")
    with TestClient(app) as client:
        assert client.get("/runs/responders").json() == ["runbook"]
        response = client.post("/runs", json={**start_body(spec_id), "responder": "runbook"})
        assert response.status_code == 201
        run_id = response.json()["id"]
        # Before the fix the full queue dropped the runner and the run ended unresolved here.
        assert adapters.respond_started.wait(5)
        paged = time.monotonic()
        wait_phase(client, run_id, "recovered")
        assert time.monotonic() - paged >= 0.6  # traffic kept running while readings settle
