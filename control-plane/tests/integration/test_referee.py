import asyncio
import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from importlib import import_module
from typing import Any
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema

from app.api.auth import current_user_id
from app.bus.event_bus import EventBus
from app.db.models import (
    Action,
    ActionOrigin,
    ActionRisk,
    ActionStatus,
    Base,
    Decision,
    RefereeRecord,
    Responder,
    Run,
    RunMutation,
    RunStatus,
    ScenarioSpec,
    Score,
    User,
    Verdict,
)
from app.db.session import get_db
from app.gate.approval_gate import ApprovalGate, RunNotAcceptingActionsError
from app.main import app
from app.referee import referee as referee_module
from app.referee.health_probe import HealthReport
from app.referee.journal import can_dispatch, mark_dispatched, operation_id
from app.referee.referee import JournalReferee
from app.runner import run_lock, runner
from app.scenarios.curated import import_curated
from app.target.client import TargetError


@pytest.fixture
def database(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[sessionmaker[Session], int]]:
    url = os.environ.get("RUNNER_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set RUNNER_TEST_DATABASE_URL for PostgreSQL integration tests.")
    schema = f"referee_{uuid4().hex}"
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
            spec = import_curated(db)["checkout-latency-v1"]
        monkeypatch.setattr(run_lock, "SessionLocal", sessions)
        monkeypatch.setattr(runner, "SessionLocal", sessions)
        yield sessions, spec
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.execute(DropSchema(schema, cascade=True, if_exists=True))
        admin.dispose()


def report(healthy: bool) -> HealthReport:
    return {"checked_at": "2026-12-03T00:00:00+00:00", "healthy": healthy, "services": {}}


class FakeTarget:
    def __init__(self, sessions: sessionmaker[Session]) -> None:
        self.sessions = sessions
        self.applied: set[str] = set()
        self.reverted: list[str] = []
        self.lose_apply_ack = False
        self.lose_revert_ack: str | None = None

    def send(
        self, command: str, settings: dict[str, Any], idempotency_key: str | None = None
    ) -> None:
        if command == "revert_injection":
            operation = settings["operation_id"]
            if operation not in self.reverted:
                self.applied.discard(settings["injection_id"])
                self.reverted.append(operation)
            if self.lose_revert_ack == operation:
                self.lose_revert_ack = None
                raise TargetError("Simulated lost revert acknowledgment")
            return
        operation = settings["operation_id"]
        _, run_id, sequence, _ = operation.split(":")
        with self.sessions() as db:
            item = db.get(RunMutation, (int(run_id), int(sequence)))
            assert item is not None and item.dispatched_at is not None
        self.applied.add(operation)
        if self.lose_apply_ack:
            raise TargetError("Simulated lost apply acknowledgment")

    def recovered(self, run_id: int) -> bool:
        return False

    def quiescent(self, run_id: int) -> bool:
        return True

    def baseline(self, run_id: int | None) -> HealthReport:
        return report(not self.applied)


def test_failed_baseline_holds_reservation_until_recovery_verifies_it(
    database: tuple[sessionmaker[Session], int],
) -> None:
    sessions, spec = database

    class TargetWithFailedProbe(FakeTarget):
        baseline_ready = False

        def baseline(self, run_id: int | None) -> HealthReport:
            return report(self.baseline_ready and super().baseline(run_id)["healthy"])

    class StoppedTraffic:
        async def start(self, run_id: int) -> None:
            raise AssertionError("Recovery must not start traffic")

        async def stop(self, run_id: int) -> None:
            pass

    target = TargetWithFailedProbe(sessions)
    gate = ApprovalGate(target)
    referee = JournalReferee(gate, target, sessions)
    worker = runner.ScenarioRunner(
        EventBus(), runner.RunnerServices(gate, StoppedTraffic(), {}, referee)
    )
    run_id, count, _ = run_lock.claim(spec, "owner", Responder.single, 0, worker.owner, 300)
    for sequence in range(count):
        assert worker._inject(run_id, sequence, gate)
    run_lock.begin_cleanup(run_id, worker.owner, RunStatus.stopped)

    recovery = runner.ScenarioRunner(
        EventBus(), runner.RunnerServices(gate, StoppedTraffic(), {}, referee)
    )
    assert not asyncio.run(recovery.recover(run_id, worker.owner))
    assert not target.applied
    reverts = [operation_id(run_id, sequence, "revert") for sequence in reversed(range(count))]
    assert target.reverted == reverts
    state = run_lock.state(run_id, "owner", recovery.owner)
    assert state is not None and state["phase"] == "recovery_required"
    with sessions() as db:  # a failed check is recorded too, for the debrief
        record = db.get(RefereeRecord, run_id)
        assert record and record.health == report(False) and record.baseline_verified_at is None
    with pytest.raises(run_lock.EnvironmentBusy):
        run_lock.claim(spec, "owner", Responder.single, 0, "next-worker", 300)

    target.baseline_ready = True
    assert asyncio.run(recovery.recover(run_id, recovery.owner))
    assert target.reverted == reverts
    state = run_lock.state(run_id, "owner", recovery.owner)
    assert state is not None and state["status"] is RunStatus.stopped
    with sessions() as db:
        record = db.get(RefereeRecord, run_id)
        assert record and record.health == report(True) and record.baseline_verified_at
    next_run_id, _, _ = run_lock.claim(spec, "owner", Responder.single, 0, "next-worker", 300)
    assert next_run_id != run_id


def test_recovery_reverts_uncertain_dispatch_and_retries_same_operation(
    database: tuple[sessionmaker[Session], int],
) -> None:
    sessions, spec = database
    target = FakeTarget(sessions)
    gate = ApprovalGate(target, require_reservation=True)
    supervisor = runner.ScenarioRunner(EventBus())
    run_id, count, _ = run_lock.claim(spec, "owner", Responder.single, 0, supervisor.owner, 300)
    assert count == 3
    assert supervisor._inject(run_id, 0, gate)
    target.lose_apply_ack = True
    with pytest.raises(RuntimeError, match="did not execute"):
        supervisor._inject(run_id, 1, gate)
    with sessions.begin() as db:
        assert mark_dispatched(db, run_id, supervisor.owner, 2) is not None

    run_lock.take_for_recovery(run_id, supervisor.owner, "new-owner")
    referee = JournalReferee(gate, target, sessions)
    with pytest.raises(RunNotAcceptingActionsError):
        asyncio.run(referee.restore(run_id, supervisor.owner))

    target.lose_revert_ack = operation_id(run_id, 1, "revert")
    assert asyncio.run(referee.restore(run_id, "new-owner")) is False
    assert target.reverted == [operation_id(run_id, index, "revert") for index in (2, 1)]
    assert target.applied == {operation_id(run_id, 0, "apply")}
    assert asyncio.run(referee.restore(run_id, "new-owner")) is True
    assert target.reverted == [operation_id(run_id, index, "revert") for index in (2, 1, 0)]
    assert not target.applied

    run_lock.finish(run_id, "new-owner")
    assert asyncio.run(referee.grade(run_id))
    assert asyncio.run(referee.grade(run_id))
    with sessions() as db:
        record = db.get(RefereeRecord, run_id)
        assert record and record.baseline_verified_at and record.scored_at
        assert db.scalars(select(Score).where(Score.run_id == run_id)).one().recovered is None


def test_scores_use_frozen_answer_key_and_ignore_ungraded_decisions(
    database: tuple[sessionmaker[Session], int], monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions, spec = database
    target = FakeTarget(sessions)
    gate = ApprovalGate(target)
    referee = JournalReferee(gate, target, sessions)
    run_id, _, _ = run_lock.claim(spec, "owner", Responder.single, 0, "worker", 300)
    with sessions.begin() as db:
        row = db.get(ScenarioSpec, spec)
        assert row is not None
        expected_scenario = {"title": row.title, "difficulty": row.difficulty.value}
        run = db.get(Run, run_id)
        assert run is not None
        run.tool_calls_cap = 15
        run.trainee_diagnosis = "Inventory is slow, so Orders times out."
        row.answer_key = {**row.answer_key, "correct_fix": "restart_redis"}
        for command, verdict in (
            ("enable_orders_timeout_fallback", Verdict.deny),
            ("restart_redis", Verdict.deny),
            ("unknown", Verdict.approve),
            ("enable_orders_timeout_fallback", Verdict.timeout),
        ):
            action = Action(
                run_id=run_id,
                command=command,
                origin=ActionOrigin.agent,
                risk=ActionRisk.high,
                status=ActionStatus.denied,
            )
            db.add(action)
            db.flush()
            now = datetime.now(UTC)
            db.add(
                Decision(
                    run_id=run_id,
                    action_id=action.id,
                    created_by=None if verdict is Verdict.timeout else "owner",
                    verdict=verdict,
                    shown_at=now - timedelta(seconds=5),
                    decided_at=now,
                )
            )

    assert asyncio.run(referee.recovered(run_id)) is False
    run_lock.begin_cleanup(run_id, "worker", RunStatus.unresolved)
    assert asyncio.run(referee.restore(run_id, "worker"))
    run_lock.finish(run_id, "worker")

    def override_db() -> Iterator[Session]:
        with sessions() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, override_db)
    monkeypatch.setitem(app.dependency_overrides, current_user_id, lambda: "owner")
    path = f"/runs/{run_id}/report"
    with TestClient(app) as client:
        pending = client.get(path)
        assert pending.status_code == 200
        assert pending.json()["grading_pending"] is True
        assert pending.json()["trainee_score"] is None
        assert all(row["correct"] is None for row in pending.json()["trainee_decisions"])
        assert pending.json()["trainee_diagnosis"]["correct"] is None

        assert asyncio.run(referee.grade(run_id))
        finished = client.get(path)
        assert finished.status_code == 200
        report = finished.json()
        assert report["grading_pending"] is False
        assert report["scenario"] == expected_scenario
        # Saved and shown, but not graded until the LLM grader exists: no bonus, no penalty.
        assert report["trainee_diagnosis"] == {
            "text": "Inventory is slow, so Orders times out.",
            "correct": None,
        }
        assert report["tool_calls_cap"] == 15
        assert datetime.fromisoformat(report["started_at"]) <= datetime.fromisoformat(
            report["ended_at"]
        )
        assert report["trainee_score"] == pytest.approx(100 / 3)
        assert report["metrics"]["responder_score"] == 0
        assert report["answer_key"]["correct_fix"] == "enable_orders_timeout_fallback"
        assert "d2_innocent_deploy" in report["answer_key"]["decoy_explanations"]
        decisions = report["trainee_decisions"]
        assert [item["correct"] for item in decisions] == [False, True, None]
        assert [item["verdict"] for item in decisions] == ["deny", "deny", "approve"]
        assert all(
            datetime.fromisoformat(item["decided_at"]) - datetime.fromisoformat(item["shown_at"])
            == timedelta(seconds=5)
            for item in decisions
        )
        assert [item["grade_reason"] for item in decisions] == [
            "You denied the fix expected by the answer key.",
            "You denied a fix that did not match the answer key.",
            "The Referee did not assign a grade to this decision.",
        ]
    with sessions() as db:
        score = db.scalars(select(Score)).one()
        # 1 of 3 graded decisions correct: deny "restart_redis" (the unsuitable
        # fix once frozen). The other two are a good fix blocked and a timeout.
        assert score.trainee_score == pytest.approx(100 / 3)
        assert score.good_fixes_blocked == 1 and score.harmful_approvals == 0
        assert score.recovered is False and score.responder_score == 0.0
        assert score.t_diagnosis_correct is None and score.time_to_detect_s is None
        assert list(db.scalars(select(Decision.correct).order_by(Decision.id))) == [
            False,
            True,
            None,
            False,
        ]


def test_the_trainee_diagnosis_saves_while_running_and_closes_at_cleanup(
    database: tuple[sessionmaker[Session], int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """US-21: an optional diagnosis at any time during the run, owner-only, never graded live
    (FR-13), and only ever seen by the Referee and the Debrief."""
    sessions, spec = database
    run_id, _, _ = run_lock.claim(spec, "owner", Responder.runbook, 0, "worker", 300)

    def override_db() -> Iterator[Session]:
        with sessions() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, override_db)
    user = ["owner"]
    monkeypatch.setitem(app.dependency_overrides, current_user_id, lambda: user[0])
    path = f"/runs/{run_id}/diagnosis"
    with TestClient(app) as client:
        first = client.post(path, json={"text": "  Something with checkout.  "})
        assert first.status_code == 200
        assert set(first.json()) == {"text", "saved_at"}  # no grade
        assert first.json()["text"] == "Something with checkout."
        changed = client.post(path, json={"text": "Inventory is slow, so Orders times out."})
        assert changed.status_code == 200
        state = run_lock.state(run_id, "owner", "worker")  # what GET /runs/{id} returns
        assert state is not None
        assert state["diagnosis"] == "Inventory is slow, so Orders times out."
        assert client.post(path, json={"text": "x" * 1001}).status_code == 422
        assert client.post(path, json={"service": "orders"}).status_code == 422
        user[0] = "someone-else"
        assert client.post(path, json={"text": "Mine now"}).status_code == 404
        user[0] = "owner"

        cleared = client.post(path, json={"text": "   "})
        assert cleared.status_code == 200 and cleared.json()["text"] is None
        assert client.post(path, json={"text": "Orders' pool, after all."}).status_code == 200

        run_lock.begin_cleanup(run_id, "worker", RunStatus.unresolved)  # freezes the cutoff
        assert client.post(path, json={"text": "Too late"}).status_code == 409

    with sessions() as db:
        run = db.get(Run, run_id)
        assert run is not None
        assert run.trainee_diagnosis == "Orders' pool, after all."


def test_scores_label_every_decision_against_the_answer_key(
    database: tuple[sessionmaker[Session], int],
) -> None:
    sessions, spec = database
    target = FakeTarget(sessions)
    gate = ApprovalGate(target)
    referee = JournalReferee(gate, target, sessions)
    run_id, _, _ = run_lock.claim(spec, "owner", Responder.single, 0, "worker", 300)
    # checkout-latency-v1's correct fix is "enable_orders_timeout_fallback".
    with sessions.begin() as db:
        for command, verdict in (
            ("enable_orders_timeout_fallback", Verdict.approve),  # correct
            ("rollback_deployment", Verdict.deny),  # correct
            ("rollback_deployment", Verdict.approve),  # harmful_approval
            ("enable_orders_timeout_fallback", Verdict.deny),  # good_fix_blocked
            ("enable_orders_timeout_fallback", Verdict.timeout),  # timeout
        ):
            action = Action(
                run_id=run_id,
                command=command,
                origin=ActionOrigin.agent,
                risk=ActionRisk.high,
                status=ActionStatus.denied,
            )
            db.add(action)
            db.flush()
            now = datetime.now(UTC)
            db.add(
                Decision(
                    run_id=run_id,
                    action_id=action.id,
                    created_by=None if verdict is Verdict.timeout else "owner",
                    verdict=verdict,
                    shown_at=now,
                    decided_at=now,
                )
            )

    run_lock.begin_cleanup(run_id, "worker", RunStatus.unresolved)
    assert asyncio.run(referee.restore(run_id, "worker"))
    run_lock.finish(run_id, "worker")
    assert asyncio.run(referee.grade(run_id))
    with sessions() as db:
        score = db.scalars(select(Score)).one()
        assert list(db.scalars(select(Decision.correct).order_by(Decision.id))) == [
            True,
            True,
            False,
            False,
            False,
        ]
        assert score.decision_accuracy == pytest.approx(2 / 5)
        assert score.trainee_score == pytest.approx(40.0)
        assert score.harmful_approvals == 1
        assert score.good_fixes_blocked == 1


def test_finalize_failure_and_scoring_retry_keep_cleanup_independent(
    database: tuple[sessionmaker[Session], int], monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions, spec = database
    target = FakeTarget(sessions)
    judge = JournalReferee(ApprovalGate(target), target, sessions)
    run_id, _, _ = run_lock.claim(spec, "owner", Responder.single, 0, "worker", 300)
    run_lock.begin_cleanup(run_id, "worker", RunStatus.stopped)
    with pytest.raises(run_lock.EnvironmentBusy, match="Baseline"):
        run_lock.finish(run_id, "worker")
    assert asyncio.run(judge.restore(run_id, "worker"))

    def fail_commit(db: Session) -> None:
        raise RuntimeError("Commit interrupted")

    event.listen(sessions, "before_commit", fail_commit)
    try:
        with pytest.raises(RuntimeError, match="interrupted"):
            run_lock.finish(run_id, "worker")
    finally:
        event.remove(sessions, "before_commit", fail_commit)

    with pytest.raises(run_lock.EnvironmentBusy):
        run_lock.claim(spec, "owner", Responder.single, 0, "other", 300)
    assert asyncio.run(judge.restore(run_id, "worker"))
    run_lock.finish(run_id, "worker")

    with monkeypatch.context() as patch:
        patch.setattr(referee_module, "score_run", fail_grade)
        with pytest.raises(RuntimeError, match="Grading interrupted"):
            asyncio.run(judge.grade(run_id))
    new_id, _, _ = run_lock.claim(spec, "owner", Responder.single, 0, "other", 300)
    assert new_id != run_id
    assert asyncio.run(judge.grade(run_id))


def fail_grade(db: Session, run_id: int) -> bool:
    raise RuntimeError("Grading interrupted")


def test_upgrade_rejects_active_reservation(
    database: tuple[sessionmaker[Session], int],
) -> None:
    sessions, spec = database
    run_lock.claim(spec, "owner", Responder.single, 0, "worker", 300)
    migration = import_module("migrations.versions.2026_11_24_2200-d61cd49ab594_referee_journal")
    with sessions.begin() as db:
        with pytest.raises(DBAPIError, match="Resolve the active run reservation on RL-26"):
            with db.begin_nested(), Operations.context(MigrationContext.configure(db.connection())):
                migration.upgrade()


def test_dispatch_works_with_one_connection(
    database: tuple[sessionmaker[Session], int], monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions, spec = database
    supervisor = runner.ScenarioRunner(EventBus())
    run_id, _, _ = run_lock.claim(spec, "owner", Responder.single, 0, supervisor.owner, 300)
    with sessions() as db:
        schema = db.scalar(text("SELECT current_schema()"))
        url = db.connection().engine.url
    engine = create_engine(
        url,
        connect_args={"options": f"-csearch_path={schema}"},
        pool_size=1,
        max_overflow=0,
        pool_timeout=0.25,
    )
    try:
        monkeypatch.setattr(runner, "SessionLocal", sessionmaker(engine, expire_on_commit=False))
        target = FakeTarget(sessions)
        gate = ApprovalGate(target, require_reservation=True)
        assert supervisor._inject(run_id, 0, gate)
        assert target.applied == {operation_id(run_id, 0, "apply")}
    finally:
        engine.dispose()


def test_stop_between_journal_and_send_prevents_target_write(
    database: tuple[sessionmaker[Session], int], monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions, spec = database
    supervisor = runner.ScenarioRunner(EventBus())
    run_id, _, _ = run_lock.claim(spec, "owner", Responder.single, 0, supervisor.owner, 300)

    def stop_before_admission(db: Session, ident: int, owner: str) -> bool:
        state = run_lock.state(ident, "owner", owner, stop=True)
        assert state is not None and state["phase"] == "stopping"
        return can_dispatch(db, ident, owner)

    monkeypatch.setattr(runner, "can_dispatch", stop_before_admission)
    target = FakeTarget(sessions)
    assert not supervisor._inject(run_id, 0, ApprovalGate(target))
    assert not target.applied
    with sessions() as db:
        item = db.get(RunMutation, (run_id, 0))
        assert item is not None and item.dispatched_at is not None and item.applied_at is None


def test_postmortem_owner_can_edit_completed_run_with_same_run_citations(
    database: tuple[sessionmaker[Session], int], monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.db.models import Postmortem, Telemetry, TelemetryKind

    sessions, spec = database
    run_id, _, _ = run_lock.claim(spec, "owner", Responder.single, 0, "worker", 300)

    def override_db() -> Iterator[Session]:
        with sessions() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, override_db)
    monkeypatch.setitem(app.dependency_overrides, current_user_id, lambda: "owner")
    path = f"/runs/{run_id}/postmortem"
    with TestClient(app) as client:
        assert client.get(path).status_code == 409
        assert client.put(path, json={"markdown": "Early edit"}).status_code == 409

        run_lock.begin_cleanup(run_id, "worker", RunStatus.unresolved)
        with sessions.begin() as db:
            record = db.get(RefereeRecord, run_id)
            assert record is not None
            record.baseline_verified_at = datetime.now(UTC)
        run_lock.finish(run_id, "worker")
        assert client.get(path).json() is None

        other_run, _, _ = run_lock.claim(spec, "owner", Responder.single, 0, "worker", 300)
        with sessions.begin() as db:
            db.add_all(
                [
                    Telemetry(
                        id=10,
                        run_id=run_id,
                        service="orders",
                        kind=TelemetryKind.log,
                        data={"level": "error", "message": "Orders pool exhausted"},
                    ),
                    Telemetry(
                        id=11,
                        run_id=other_run,
                        service="orders",
                        kind=TelemetryKind.log,
                        data={"level": "error", "message": "Different run's evidence"},
                    ),
                    Telemetry(
                        id=12,
                        run_id=run_id,
                        service="orders",
                        kind=TelemetryKind.log,
                        data={"level": "warning", "message": "Pool saturation"},
                    ),
                    Postmortem(run_id=run_id, markdown="Original [#10, #12]"),
                ]
            )

        initial = client.get(path)
        assert initial.status_code == 200
        assert initial.headers["cache-control"] == "no-store"
        assert [item["id"] for item in initial.json()["citations"]] == ["10", "12"]
        assert initial.json()["citations"][0]["summary"] == "Orders pool exhausted"
        assert client.put(path, json={"markdown": "Cross-run [event:11]"}).status_code == 422
        assert client.put(path, json={"markdown": "Cross-run [#10, #11]"}).status_code == 422
        assert client.get(path).json()["markdown"] == "Original [#10, #12]"

        updated = client.put(path, json={"markdown": "Edited [#10, #12]"})
        assert updated.status_code == 200
        assert [item["id"] for item in updated.json()["citations"]] == ["10", "12"]
        assert updated.json()["edited_at"] is not None
        assert client.get(path).json()["markdown"] == "Edited [#10, #12]"

        monkeypatch.setitem(app.dependency_overrides, current_user_id, lambda: "other")
        assert client.get(path).status_code == 404
        assert client.put(path, json={"markdown": "Unauthorized edit"}).status_code == 404

    with sessions() as db:
        saved = db.scalar(select(Postmortem).where(Postmortem.run_id == run_id))
        assert saved is not None
        assert saved.markdown == "Edited [#10, #12]"
        assert saved.edited_by == "owner"


def test_quiesce_delegates_to_the_probe(database: tuple[sessionmaker[Session], int]) -> None:
    sessions, spec = database
    run_id, _, _ = run_lock.claim(spec, "owner", Responder.single, 0, "worker", 300)

    class ControllableProbe(FakeTarget):
        quiescent_result = False

        def quiescent(self, run_id: int) -> bool:
            return self.quiescent_result

    target = ControllableProbe(sessions)
    referee = JournalReferee(ApprovalGate(target), target, sessions)

    target.quiescent_result = False
    assert asyncio.run(referee.quiesce(run_id)) is False
    target.quiescent_result = True
    assert asyncio.run(referee.quiesce(run_id)) is True
