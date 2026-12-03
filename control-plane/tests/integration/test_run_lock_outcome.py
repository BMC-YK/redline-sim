# White-box coverage for run_lock.outcome(): the poll primitive the
# benchmark runner (and any future caller) uses to learn when a run has
# finished without hanging forever on a stuck cleanup.

import os
from collections.abc import Iterator
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema

from app.db.models import Base, RefereeRecord, Responder, RunReservation, RunStatus, User
from app.runner import run_lock
from app.scenarios.curated import import_curated


@pytest.fixture
def database(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[sessionmaker[Session], int]]:
    url = os.environ.get("RUNNER_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set RUNNER_TEST_DATABASE_URL to run the PostgreSQL run_lock tests.")
    schema = f"outcome_{uuid4().hex}"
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


def test_outcome_is_none_while_the_run_is_still_active(
    database: tuple[sessionmaker[Session], int],
) -> None:
    _, spec_id = database
    run_id, _, _ = run_lock.claim(spec_id, "owner", Responder.single, 0, "worker", 300)
    assert run_lock.outcome(run_id) is None


def test_outcome_returns_the_final_status_once_finished(
    database: tuple[sessionmaker[Session], int],
) -> None:
    sessions, spec_id = database
    run_id, _, _ = run_lock.claim(spec_id, "owner", Responder.single, 0, "worker", 300)
    run_lock.begin_cleanup(run_id, "worker", RunStatus.stopped)
    with sessions.begin() as db:
        record = db.get(RefereeRecord, run_id)
        assert record is not None
        record.baseline_verified_at = datetime.now(UTC)
    run_lock.finish(run_id, "worker")

    assert run_lock.outcome(run_id) is RunStatus.stopped


def test_outcome_raises_recovery_required_instead_of_hanging(
    database: tuple[sessionmaker[Session], int],
) -> None:
    sessions, spec_id = database
    run_id, _, _ = run_lock.claim(spec_id, "owner", Responder.single, 0, "worker", 300)
    with sessions.begin() as db:
        lease = db.get(RunReservation, 1)
        assert lease is not None
        lease.phase = "recovery_required"

    with pytest.raises(run_lock.RecoveryRequired):
        run_lock.outcome(run_id)
