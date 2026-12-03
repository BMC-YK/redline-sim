import os
from collections.abc import Callable, Iterator
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema

from app.api import environment
from app.api.auth import current_user_id
from app.db.models import (
    Action,
    ActionOrigin,
    ActionStatus,
    Base,
    Responder,
    Run,
    RunMutation,
    RunReservation,
    RunStatus,
    User,
)
from app.gate.approval_gate import ApprovalGate
from app.main import app
from app.referee.journal import mark_dispatched
from app.runner import run_lock, runner
from app.scenarios.curated import import_curated
from app.target.client import TargetError
from app.target.fake import FakeTargetClient


@pytest.fixture
def database(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[sessionmaker[Session], int]]:
    url = os.environ.get("RUNNER_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set RUNNER_TEST_DATABASE_URL to run the PostgreSQL environment tests.")
    schema = f"environment_{uuid4().hex}"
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
        monkeypatch.setattr(environment, "SessionLocal", sessions)
        yield sessions, spec_id
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.execute(DropSchema(schema, cascade=True, if_exists=True))
        admin.dispose()


class RecordingTraffic:
    def __init__(self) -> None:
        self.stopped: list[int] = []

    async def start(self, run_id: int) -> None:
        raise AssertionError("Reset must not start traffic")

    async def stop(self, run_id: int) -> None:
        self.stopped.append(run_id)


class ResetReferee:
    """Only the reset's baseline check is allowed; reset bypasses the rest of the lifecycle.

    While it runs, a Start tries to claim the environment, as a second user's click would."""

    def __init__(self) -> None:
        self.baseline_ok = True
        self.checked: list[int | None] = []
        self.start_during_reset: Callable[[], object] = lambda: None
        self.start_refused = False

    async def verify_reset(self, run_id: int | None) -> bool:
        self.checked.append(run_id)
        try:
            self.start_during_reset()
        except run_lock.EnvironmentBusy:
            self.start_refused = True
        return self.baseline_ok

    async def recovered(self, run_id: int) -> bool:
        raise AssertionError("Reset must not call the referee")

    async def quiesce(self, run_id: int) -> bool:
        raise AssertionError("Reset must not call the referee")

    async def restore(self, run_id: int, owner: str) -> bool:
        raise AssertionError("Reset must not call the referee")

    async def grade(self, run_id: int) -> bool:
        raise AssertionError("Reset must not call the referee")


Target = tuple[FakeTargetClient, RecordingTraffic, ResetReferee]


@pytest.fixture
def target(monkeypatch: pytest.MonkeyPatch) -> Iterator[Target]:
    fake = FakeTargetClient()
    traffic = RecordingTraffic()
    referee = ResetReferee()
    services = runner.RunnerServices(ApprovalGate(fake), traffic, {}, referee)
    monkeypatch.setattr(app.state, "runner_services", services, raising=False)
    app.dependency_overrides[current_user_id] = lambda: "owner"
    try:
        yield fake, traffic, referee
    finally:
        app.dependency_overrides.pop(current_user_id, None)


def lease(sessions: sessionmaker[Session]) -> RunReservation:
    with sessions() as db:
        found = db.get(RunReservation, 1)
        assert found is not None
        return found


def test_reset_without_configured_target_returns_503(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app.state, "runner_services", None, raising=False)
    # main.py's lifespan only ever sets app.state.gate, never clears it, so an
    # earlier test that configured a real gate would otherwise leak into this one.
    monkeypatch.delattr(app.state, "gate", raising=False)
    app.dependency_overrides[current_user_id] = lambda: "owner"
    try:
        with TestClient(app) as client:
            assert client.post("/environment/reset").status_code == 503
    finally:
        app.dependency_overrides.pop(current_user_id, None)


def test_reset_requires_authentication(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app.state, "runner_services", None, raising=False)
    with TestClient(app) as client:
        assert client.post("/environment/reset").status_code == 401


def test_reset_with_no_run_resets_the_target(
    database: tuple[sessionmaker[Session], int],
    target: Target,
) -> None:
    sessions, _ = database
    fake, traffic, referee = target
    with TestClient(app) as client:
        response = client.post("/environment/reset")
    assert (response.status_code, response.content) == (204, b"")
    assert fake.received == [("reset_environment", {})]
    assert traffic.stopped == []
    assert referee.checked == [None]
    assert (lease(sessions).run_id, lease(sessions).phase) == (None, "idle")


def test_reset_ends_a_stuck_run_logs_it_and_frees_the_environment(
    database: tuple[sessionmaker[Session], int],
    target: Target,
) -> None:
    sessions, spec_id = database
    fake, traffic, referee = target
    run_id, _, _ = run_lock.claim(spec_id, "owner", Responder.single, 0, "stuck-owner", 300)
    with sessions.begin() as db:
        assert mark_dispatched(db, run_id, "stuck-owner", 0) is not None

    with TestClient(app) as client:
        response = client.post("/environment/reset")

    assert response.status_code == 204
    assert fake.received == [("reset_environment", {})]
    assert traffic.stopped == [run_id]
    assert referee.checked == [run_id]
    after = lease(sessions)
    assert (after.run_id, after.owner, after.deadline, after.outcome, after.phase) == (
        None,
        None,
        None,
        None,
        "idle",
    )
    with sessions() as db:
        run = db.get(Run, run_id)
        assert run is not None and run.status is RunStatus.unresolved and run.ended_at
        action = db.scalars(select(Action).where(Action.run_id == run_id)).one()
        assert (action.command, action.origin, action.status) == (
            "reset_environment",
            ActionOrigin.system,
            ActionStatus.executed,
        )
        mutation = db.get(RunMutation, (run_id, 0))
        assert mutation is not None and mutation.reverted_at is not None
    # The old Runner can no longer write, and a new run can claim the environment.
    with pytest.raises(run_lock.EnvironmentBusy):
        run_lock.stopping(run_id, "stuck-owner")
    new_run_id, _, _ = run_lock.claim(spec_id, "owner", Responder.single, 0, "new-owner", 300)
    assert new_run_id != run_id


def test_a_failed_reset_keeps_the_environment_locked_until_a_retry_succeeds(
    database: tuple[sessionmaker[Session], int],
    target: Target,
) -> None:
    sessions, spec_id = database
    fake, _, _ = target
    run_id, _, _ = run_lock.claim(spec_id, "owner", Responder.single, 0, "stuck-owner", 300)
    fake.fail_with = TargetError("inventory unreachable")
    with TestClient(app) as client:
        assert client.post("/environment/reset").status_code == 502
        assert (lease(sessions).run_id, lease(sessions).phase) == (run_id, "resetting")
        with pytest.raises(run_lock.EnvironmentBusy):
            run_lock.claim(spec_id, "owner", Responder.single, 0, "new-owner", 300)
        with sessions() as db:  # the failed attempt's action row was rolled back
            assert db.scalars(select(Action).where(Action.run_id == run_id)).all() == []

        fake.fail_with = None
        assert client.post("/environment/reset").status_code == 204
    assert (lease(sessions).run_id, lease(sessions).phase) == (None, "idle")


def test_a_start_during_the_reset_is_refused_and_cannot_be_cleared(
    database: tuple[sessionmaker[Session], int], target: Target
) -> None:
    sessions, spec_id = database
    _, _, referee = target
    # No run is active, so only the reset's own hold on the reservation stops the Start.
    referee.start_during_reset = lambda: run_lock.claim(
        spec_id, "owner", Responder.single, 0, "racing-owner", 300
    )
    with TestClient(app) as client:
        assert client.post("/environment/reset").status_code == 204
    assert referee.start_refused
    with sessions() as db:  # the racing Start made no run for the reset to wipe
        assert db.scalars(select(Run.id)).all() == []


def test_the_lock_stays_held_until_the_baseline_is_verified(
    database: tuple[sessionmaker[Session], int], target: Target
) -> None:
    sessions, spec_id = database
    _, _, referee = target
    run_id, _, _ = run_lock.claim(spec_id, "owner", Responder.single, 0, "stuck-owner", 300)
    referee.baseline_ok = False
    with TestClient(app) as client:
        assert client.post("/environment/reset").status_code == 503
        assert (lease(sessions).run_id, lease(sessions).phase) == (run_id, "resetting")
        with pytest.raises(run_lock.EnvironmentBusy):
            run_lock.claim(spec_id, "owner", Responder.single, 0, "new-owner", 300)

        referee.baseline_ok = True
        assert client.post("/environment/reset").status_code == 204
    assert (lease(sessions).run_id, lease(sessions).phase) == (None, "idle")
