"""Approving the same action twice must not apply its command twice.

Scenario from review: the target applies the command, then the database
commit fails, so the action still looks pending and the approval is retried.
Needs TEST_DATABASE_URL (a real Postgres); skipped otherwise.
"""

import os
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.commands.base import Command
from app.db import models as m
from app.gate.approval_gate import ApprovalGate
from app.target.fake import FakeTargetClient

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")


class RetryRollback(Command):
    name = "retry_test_rollback"
    risk = m.ActionRisk.high


@dataclass
class FakeClock:
    time: datetime

    def now(self) -> datetime:
        return self.time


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


def make_training_run(db: Session, user_id: str = "retry-user") -> m.Run:
    if db.get(m.User, user_id) is None:
        db.add(m.User(id=user_id, email=f"{user_id}@example.com"))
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
        created_by=user_id,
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


def test_expire_pending_denies_only_actions_older_than_the_timeout(db: Session) -> None:
    clock = FakeClock(datetime(2026, 1, 1, tzinfo=UTC))
    gate = ApprovalGate(target=FakeTargetClient(), clock=clock, timeout=timedelta(hours=1))
    run = make_training_run(db)
    overdue = gate.submit(db, run.id, RetryRollback(version="old"), m.ActionOrigin.agent)
    db.commit()

    clock.time += timedelta(minutes=30)
    fresh = gate.submit(db, run.id, RetryRollback(version="new"), m.ActionOrigin.agent)
    db.commit()

    clock.time += timedelta(minutes=31)  # overdue is now 61 min old, fresh is 31 min old
    expired = gate.expire_pending(db)
    db.commit()

    assert [action.id for action in expired] == [overdue.id]
    db.refresh(overdue)
    db.refresh(fresh)
    assert overdue.status is m.ActionStatus.denied
    assert fresh.status is m.ActionStatus.pending
    decision = db.scalars(select(m.Decision).where(m.Decision.action_id == overdue.id)).one()
    assert decision.verdict is m.Verdict.timeout and decision.created_by is None


def test_cancel_pending_only_affects_the_given_runs_actions(db: Session) -> None:
    gate = ApprovalGate(target=FakeTargetClient(), timeout=timedelta(hours=1))
    run = make_training_run(db)
    other_run = make_training_run(db)
    mine = gate.submit(db, run.id, RetryRollback(version="mine"), m.ActionOrigin.agent)
    theirs = gate.submit(db, other_run.id, RetryRollback(version="theirs"), m.ActionOrigin.agent)
    db.commit()

    cancelled = gate.cancel_pending(db, run.id)
    db.commit()

    assert [action.id for action in cancelled] == [mine.id]
    db.refresh(mine)
    db.refresh(theirs)
    assert mine.status is m.ActionStatus.cancelled
    assert theirs.status is m.ActionStatus.pending


def test_cancel_pending_records_overdue_actions_as_timeouts(db: Session) -> None:
    clock = FakeClock(datetime(2026, 1, 1, tzinfo=UTC))
    gate = ApprovalGate(target=FakeTargetClient(), clock=clock, timeout=timedelta(seconds=20))
    run = make_training_run(db)
    overdue = gate.submit(db, run.id, RetryRollback(version="old"), m.ActionOrigin.agent)
    clock.time += timedelta(seconds=15)
    fresh = gate.submit(db, run.id, RetryRollback(version="new"), m.ActionOrigin.agent)
    db.commit()

    clock.time += timedelta(seconds=10)  # overdue is 25 s old, fresh 10 s
    cancelled = gate.cancel_pending(db, run.id)
    db.commit()

    assert [action.id for action in cancelled] == [fresh.id]
    db.refresh(overdue)
    assert overdue.status is m.ActionStatus.denied
    decision = db.scalars(select(m.Decision).where(m.Decision.action_id == overdue.id)).one()
    assert decision.verdict is m.Verdict.timeout
    assert decision.decided_at == datetime(2026, 1, 1, 0, 0, 20, tzinfo=UTC)


def test_an_auto_approval_policy_runs_high_risk_fixes_without_a_human(db: Session) -> None:
    """The runbook bot's training runs use the auto policy: no approval card, no timeout."""
    target = FakeTargetClient()
    gate = ApprovalGate(target=target, timeout=timedelta(hours=1))
    run = make_training_run(db)
    run.approval_policy = m.ApprovalPolicy.auto
    db.flush()

    action = gate.submit(db, run.id, RetryRollback(version="v3"), m.ActionOrigin.agent)

    assert action.status is m.ActionStatus.executed
    assert action.decision is not None and action.decision.verdict is m.Verdict.auto_approve
    assert target.received == [("retry_test_rollback", {"version": "v3"})]
