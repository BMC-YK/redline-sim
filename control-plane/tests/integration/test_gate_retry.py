"""Approving the same action twice must not apply its command twice.

Scenario from review: the target applies the command, then the database
commit fails, so the action still looks pending and the approval is retried.
Needs TEST_DATABASE_URL (a real Postgres); skipped otherwise.
"""

import os
from collections.abc import Iterator
from datetime import timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.commands.base import Command
from app.db import models as m
from app.gate.approval_gate import ApprovalGate
from app.target.fake import FakeTargetClient

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")


class RetryRollback(Command):
    name = "retry_test_rollback"
    risk = m.ActionRisk.high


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


def make_training_run(db: Session) -> m.Run:
    db.add(m.User(id="retry-user", email="r@example.com"))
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
        created_by="retry-user",
        responder=m.Responder.single,
        mode=m.RunMode.training,
        approval_policy=m.ApprovalPolicy.manual,
        seed=1,
    )
    db.add(run)
    db.flush()
    return run


def test_retried_approval_after_failed_commit_applies_command_once(db: Session) -> None:
    target = FakeTargetClient()
    gate = ApprovalGate(target=target, timeout=timedelta(hours=1))
    run = make_training_run(db)
    action = gate.submit(db, run.id, RetryRollback(version="v2"), m.ActionOrigin.agent)
    db.commit()

    # First approval reaches the target, then the commit fails.
    gate.decide(db, action.id, m.Verdict.approve, "retry-user")
    db.rollback()
    db.refresh(action)
    assert action.status is m.ActionStatus.pending  # looks like nothing happened

    # The user retries the approval.
    gate.decide(db, action.id, m.Verdict.approve, "retry-user")
    db.commit()

    assert action.status is m.ActionStatus.executed
    assert target.attempts == 2  # the gate did send twice...
    assert target.received == [("retry_test_rollback", {"version": "v2"})]  # ...applied once
