"""Model behaviour that only a real Postgres can show.

Needs TEST_DATABASE_URL pointing at an empty database; skipped otherwise.
Each test runs in a transaction that is rolled back.
"""

import os
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db import models as m

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")


@pytest.fixture(scope="module")
def engine():
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL not set")
    eng = create_engine(TEST_DATABASE_URL)
    m.Base.metadata.drop_all(eng)
    m.Base.metadata.create_all(eng)
    yield eng
    m.Base.metadata.drop_all(eng)
    eng.dispose()


@pytest.fixture
def db(engine) -> Iterator[Session]:
    with engine.connect() as conn:
        outer = conn.begin()
        with Session(bind=conn, join_transaction_mode="create_savepoint") as session:
            yield session
        outer.rollback()


def make_run(db: Session) -> m.Run:
    if db.get(m.User, "u1") is None:
        db.add(m.User(id="u1", email="u1@example.com"))
    spec = m.ScenarioSpec(
        title="t",
        difficulty=m.Difficulty.easy,
        learning_goal="g",
        fault={},
        alert_text="a",
        answer_key={},
        source=m.SpecSource.curated,
    )
    db.add(spec)
    db.flush()
    run = m.Run(
        spec_id=spec.id,
        created_by="u1",
        responder=m.Responder.single,
        mode=m.RunMode.training,
        approval_policy=m.ApprovalPolicy.manual,
        seed=1,
    )
    db.add(run)
    db.flush()
    return run


def add_action(db: Session, run: m.Run) -> m.Action:
    action = m.Action(
        run_id=run.id, command="restart", origin=m.ActionOrigin.agent, risk=m.ActionRisk.high
    )
    db.add(action)
    db.flush()
    return action


def make_decision(action: m.Action, run_id: int) -> m.Decision:
    return m.Decision(
        action_id=action.id,
        run_id=run_id,
        verdict=m.Verdict.approve,
        shown_at=datetime.now(UTC),
        correct=True,
    )


def test_deleting_a_run_with_loaded_children_deletes_them(db: Session) -> None:
    run = make_run(db)
    action = add_action(db, run)
    db.add_all(
        [
            m.Fault(run_id=run.id, kind=m.FaultKind.fault, type="f1"),
            m.Telemetry(run_id=run.id, service="orders", kind=m.TelemetryKind.log, data={}),
            m.AgentStep(run_id=run.id, step_number=1, agent="a", tool="t"),
            make_decision(action, run.id),
            m.Score(run_id=run.id),
            m.Postmortem(run_id=run.id, markdown="# pm"),
        ]
    )
    db.flush()
    db.expire_all()
    # Load every child collection first: this is the case that used to fail,
    # because the ORM tried to set the children's run_id to NULL.
    loaded = db.get(m.Run, run.id)
    assert loaded is not None
    assert loaded.faults and loaded.telemetry and loaded.agent_steps and loaded.actions
    assert loaded.decisions and loaded.score and loaded.postmortem
    assert loaded.actions[0].decision is not None

    db.delete(loaded)
    db.flush()

    for model in (m.Fault, m.Telemetry, m.AgentStep, m.Action, m.Decision, m.Score, m.Postmortem):
        assert db.scalar(select(func.count()).select_from(model)) == 0, model.__name__


def test_decision_must_belong_to_its_actions_run(db: Session) -> None:
    run_a, run_b = make_run(db), make_run(db)
    action_in_a = add_action(db, run_a)

    db.add(make_decision(action_in_a, run_b.id))  # wrong run
    with pytest.raises(IntegrityError):
        db.flush()


def test_decision_with_matching_run_is_accepted(db: Session) -> None:
    run = make_run(db)
    action = add_action(db, run)
    decision = make_decision(action, run.id)
    db.add(decision)
    db.flush()
    db.expire_all()

    loaded = db.get(m.Decision, decision.id)
    assert loaded is not None
    assert loaded.action.id == action.id
    assert loaded.run.id == run.id
