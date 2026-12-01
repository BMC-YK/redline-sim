import os
from collections.abc import Iterator
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema

from app.api.auth import current_user_id
from app.db.models import Base, Responder, RunReservation, User
from app.gate.approval_gate import ApprovalGate
from app.main import app
from app.runner import run_lock, runner
from app.scenarios.curated import import_curated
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
        yield sessions, spec_id
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.execute(DropSchema(schema, cascade=True, if_exists=True))
        admin.dispose()


# Reset must not touch traffic or the referee: it bypasses the normal run
# lifecycle entirely, so any call into these is a bug.
class UnusedTraffic:
    async def start(self, run_id: int) -> None:
        raise AssertionError("Reset must not start traffic")

    async def stop(self, run_id: int) -> None:
        raise AssertionError("Reset must not stop traffic")


class UnusedReferee:
    async def recovered(self, run_id: int) -> bool:
        raise AssertionError("Reset must not call the referee")

    async def quiesce(self, run_id: int) -> bool:
        raise AssertionError("Reset must not call the referee")

    async def restore(self, run_id: int, owner: str) -> bool:
        raise AssertionError("Reset must not call the referee")

    async def grade(self, run_id: int) -> bool:
        raise AssertionError("Reset must not call the referee")


def test_reset_without_configured_gate_returns_503(monkeypatch: pytest.MonkeyPatch) -> None:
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


def test_reset_reverts_target_and_clears_a_stuck_lock(
    database: tuple[sessionmaker[Session], int], monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions, spec_id = database
    target = FakeTargetClient()
    services = runner.RunnerServices(ApprovalGate(target), UnusedTraffic(), {}, UnusedReferee())
    monkeypatch.setattr(app.state, "runner_services", services, raising=False)
    app.dependency_overrides[current_user_id] = lambda: "owner"
    try:
        with TestClient(app) as client:
            run_id, _, _ = run_lock.claim(spec_id, "owner", Responder.single, 0, "stuck-owner", 300)
            with sessions() as db:
                lease = db.get(RunReservation, 1)
                assert lease is not None and lease.run_id == run_id

            response = client.post("/environment/reset")

            assert response.status_code == 204
            assert response.content == b""
            assert target.received == [("reset_environment", {})]
            with sessions() as db:
                lease = db.get(RunReservation, 1)
                assert lease is not None
                assert lease.run_id is None
                assert lease.owner is None
                assert lease.deadline is None
                assert lease.outcome is None
                assert lease.phase == "idle"

            new_run_id, _, _ = run_lock.claim(
                spec_id, "owner", Responder.single, 0, "new-owner", 300
            )
            assert new_run_id != run_id
    finally:
        app.dependency_overrides.pop(current_user_id, None)
