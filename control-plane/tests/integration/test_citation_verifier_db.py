import os
from collections.abc import Iterator
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema

from app.db.models import (
    ApprovalPolicy,
    Base,
    Difficulty,
    Responder,
    Run,
    RunMode,
    ScenarioSpec,
    SpecSource,
    Telemetry,
    TelemetryKind,
    User,
)
from app.scribe.citation_verifier import (
    UncitedClaims,
    event_ids_for_run,
    generate_with_citation_check,
)


@pytest.fixture
def database(monkeypatch: pytest.MonkeyPatch) -> Iterator[sessionmaker[Session]]:
    url = os.environ.get("RUNNER_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set RUNNER_TEST_DATABASE_URL to run the PostgreSQL citation tests.")
    schema = f"citation_{uuid4().hex}"
    admin = create_engine(url)
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    try:
        with admin.begin() as connection:
            connection.execute(CreateSchema(schema))
        Base.metadata.create_all(engine)
        sessions = sessionmaker(engine, expire_on_commit=False)
        with sessions.begin() as db:
            db.add(User(id="owner", email="owner@example.invalid"))
        yield sessions
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.execute(DropSchema(schema, cascade=True, if_exists=True))
        admin.dispose()


def make_run_with_telemetry(sessions: sessionmaker[Session], count: int) -> tuple[int, list[int]]:
    with sessions.begin() as db:
        spec = ScenarioSpec(
            title="t",
            difficulty=Difficulty.easy,
            learning_goal="g",
            fault={},
            alert_text="a",
            answer_key={},
            source=SpecSource.curated,
        )
        db.add(spec)
        db.flush()
        run = Run(
            spec_id=spec.id,
            created_by="owner",
            responder=Responder.single,
            mode=RunMode.training,
            approval_policy=ApprovalPolicy.manual,
            seed=0,
        )
        db.add(run)
        db.flush()
        event_ids = []
        for _ in range(count):
            telemetry = Telemetry(
                run_id=run.id,
                service="orders",
                kind=TelemetryKind.metric,
                data={"name": "checkout_error_rate", "value": 0.1},
            )
            db.add(telemetry)
            db.flush()
            event_ids.append(telemetry.id)
        return run.id, event_ids


def test_event_ids_for_run_returns_only_this_runs_telemetry(
    database: sessionmaker[Session],
) -> None:
    run_id, event_ids = make_run_with_telemetry(database, 2)
    other_run_id, other_event_ids = make_run_with_telemetry(database, 1)

    with database() as db:
        assert event_ids_for_run(db, run_id) == set(event_ids)
        assert event_ids_for_run(db, other_run_id) == set(other_event_ids)


def test_postmortem_generation_regenerates_once_against_real_telemetry(
    database: sessionmaker[Session],
) -> None:
    run_id, event_ids = make_run_with_telemetry(database, 1)
    real_id = event_ids[0]

    with database() as db:
        valid_ids = event_ids_for_run(db, run_id)

    attempts = [
        [{"text": "made up claim", "cited_event_ids": [real_id + 1000]}],
        [{"text": "grounded claim", "cited_event_ids": [real_id]}],
    ]
    calls = iter(attempts)
    result = generate_with_citation_check(lambda: next(calls), valid_ids)
    assert [c.text for c in result] == ["grounded claim"]


def test_postmortem_generation_fails_when_still_uncited_after_regeneration(
    database: sessionmaker[Session],
) -> None:
    run_id, _ = make_run_with_telemetry(database, 1)

    with database() as db:
        valid_ids = event_ids_for_run(db, run_id)

    with pytest.raises(UncitedClaims):
        generate_with_citation_check(
            lambda: [{"text": "never real", "cited_event_ids": [999999]}], valid_ids
        )
