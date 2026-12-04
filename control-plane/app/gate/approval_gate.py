"""The Approval Gate: the only code allowed to send Commands to the target app.

Rules for a submitted command:
  system command            -> executed immediately
  agent, low risk           -> executed immediately
  agent, high risk, bench.  -> executed immediately, logged as auto_approve
  agent, high risk, auto    -> the same, for a run whose approval policy is auto (the
                               runbook bot's training runs)
  agent, high risk, training-> held as pending until a human decides, or it is
                               denied automatically after `timeout`

There is no background timer: whatever reads a pending action (a decision, the agents
waiting on it, run cleanup) first denies it if its deadline has passed, stamped at the
deadline itself, so the 20 s holds however late it is noticed.

Every command becomes a row in `actions` (that is the log), and every
approve/deny/timeout/auto_approve becomes a row in `decisions`.

The gate never commits: the caller owns the transaction. Time comes from an
injected clock so tests can move it forward instead of waiting.
"""

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Protocol

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.commands.base import Command, UnknownCommandError
from app.config import APPROVAL_TIMEOUT_SECONDS
from app.db.models import (
    Action,
    ActionOrigin,
    ActionRisk,
    ActionStatus,
    ApprovalPolicy,
    Decision,
    Run,
    RunMode,
    RunMutation,
    RunReservation,
    RunStatus,
    Verdict,
)
from app.referee.journal import operation_id
from app.target.client import TargetClient, TargetError

log = logging.getLogger(__name__)


class Clock(Protocol):
    def now(self) -> datetime: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


class GateError(Exception):
    """Base class for errors the API turns into 4xx responses."""


class ActionNotFoundError(GateError):
    pass


class ActionNotPendingError(GateError):
    """The action was already decided, timed out, cancelled or never needed a decision."""


class RunNotFoundError(GateError):
    pass


class RunNotAcceptingActionsError(GateError):
    pass


def lock_target_writes(db: Session, run_id: int) -> None:
    db.execute(text("SELECT pg_advisory_xact_lock(202627, :run_id)"), {"run_id": run_id})


HUMAN_VERDICTS = (Verdict.approve, Verdict.deny)


@dataclass
class ApprovalGate:
    target: TargetClient
    clock: Clock = field(default_factory=SystemClock)
    timeout: timedelta = timedelta(seconds=APPROVAL_TIMEOUT_SECONDS)
    require_reservation: bool = False

    def _check_admission(self, db: Session, run: Run) -> None:
        if self.require_reservation:
            lock_target_writes(db, run.id)
            lease = db.get(RunReservation, 1, populate_existing=True)
            if (
                lease is None
                or lease.run_id != run.id
                or lease.outcome is not None
                or lease.deadline is None
                or self.clock.now() >= lease.deadline
                or lease.phase not in {"starting", "running"}
            ):
                raise RunNotAcceptingActionsError("Run is no longer accepting actions")
        if run.status is not RunStatus.running:
            raise RunNotAcceptingActionsError("Run is no longer accepting actions")

    def require_cleanup_access(self, db: Session, run_id: int, owner: str) -> None:
        lease = db.get(RunReservation, 1, populate_existing=True)
        if (
            lease is None
            or lease.run_id != run_id
            or lease.owner != owner
            or lease.phase != "cleaning"
            or lease.outcome is None
        ):
            raise RunNotAcceptingActionsError("Run does not own the cleanup reservation")

    def revert_scenario_mutation(self, db: Session, run_id: int, owner: str, sequence: int) -> None:
        lock_target_writes(db, run_id)
        self.require_cleanup_access(db, run_id, owner)
        item = db.get(RunMutation, (run_id, sequence), with_for_update=True)
        if item is None or item.dispatched_at is None or item.reverted_at is not None:
            return
        self.target.send(
            "revert_injection",
            {
                "operation_id": operation_id(run_id, sequence, "revert"),
                "injection_id": operation_id(run_id, sequence, "apply"),
            },
        )
        item.reverted_at = self.clock.now()

    def reset_environment(self, db: Session, run_id: int | None) -> None:
        """POST /environment/reset: return every service to baseline, whatever is active.

        The caller must hold the reservation (``run_lock.take_for_reset``), which replaces
        submit()'s admission check. The reset is logged as a system action of the run it
        ends; with no run there is no actions row to log it to, so it goes to the log only.
        On failure the TargetError propagates and the caller's transaction rolls back.
        """
        if run_id is None:
            self.target.send("reset_environment", {})
            log.info("environment reset with no run active")
            return
        action = Action(
            run_id=run_id,
            command="reset_environment",
            settings={},
            origin=ActionOrigin.system,
            risk=ActionRisk.high,
            status=ActionStatus.pending,
            created_at=self.clock.now(),
        )
        db.add(action)
        db.flush()
        self.target.send("reset_environment", {})
        action.status = ActionStatus.executed
        log.info("action %s (reset_environment) executed: run %s ended", action.id, run_id)

    # ------------------------------------------------------------ submit

    def submit(
        self,
        db: Session,
        run_id: int,
        command: Command,
        origin: ActionOrigin,
        reasoning: str | None = None,
        cited_event_ids: Sequence[int] = (),
    ) -> Action:
        """Log a command and either run it now or hold it for a human."""
        run = db.get(Run, run_id)
        if run is None:
            raise RunNotFoundError(run_id)
        self._check_admission(db, run)

        now = self.clock.now()
        action = Action(
            run_id=run_id,
            command=command.name,
            settings=command.settings,
            origin=origin,
            risk=command.risk,
            reasoning=reasoning,
            cited_event_ids=list(cited_event_ids),
            status=ActionStatus.pending,
            created_at=now,
        )
        db.add(action)
        db.flush()  # assigns action.id

        if origin is ActionOrigin.system or command.risk is ActionRisk.low:
            self._execute(action, command)
        elif run.mode is RunMode.benchmark or run.approval_policy is ApprovalPolicy.auto:
            self._record_decision(db, action, Verdict.auto_approve, user_id=None, now=now)
            self._execute(action, command)
        else:
            log.info("action %s (%s) waiting for approval", action.id, action.command)

        return action

    # ------------------------------------------------------------ decide

    def decide(
        self,
        db: Session,
        action_id: int,
        verdict: Verdict,
        user_id: str,
        reason: str | None = None,
    ) -> Action:
        """Apply a human's approve/deny to a pending action."""
        if verdict not in HUMAN_VERDICTS:
            raise ValueError(f"a human can only approve or deny, not {verdict.value}")

        run = db.scalar(select(Run).join(Action).where(Action.id == action_id))
        if run is None or run.created_by != user_id:
            raise ActionNotFoundError(action_id)
        self._check_admission(db, run)
        # Gate admission precedes action locks to match cleanup's lock order.
        action = db.get(Action, action_id, with_for_update=True, populate_existing=True)
        if action is None:
            raise ActionNotFoundError(action_id)

        now = self.clock.now()
        # A decision that arrives after the deadline loses, even if the
        # background expiry has not run yet.
        self.expire_if_overdue(db, action)

        if action.status is not ActionStatus.pending:
            raise ActionNotPendingError(f"action {action_id} is {action.status.value}")

        self._record_decision(db, action, verdict, user_id=user_id, now=now, reason=reason)
        if verdict is Verdict.approve:
            try:
                command = Command.from_saved(action.command, action.settings)
            except UnknownCommandError:
                log.error("action %s: no Command class named %r", action.id, action.command)
                action.status = ActionStatus.failed
            else:
                self._execute(action, command)
        else:
            action.status = ActionStatus.denied
            log.info("action %s denied by %s", action.id, user_id)
        return action

    # ------------------------------------------------------- timeouts / stop

    def expire_pending(self, db: Session, run_id: int | None = None) -> list[Action]:
        """Deny every pending action past its deadline (one run's, or all)."""
        now = self.clock.now()
        query = select(Action).where(
            Action.status == ActionStatus.pending, Action.created_at <= now - self.timeout
        )
        if run_id is not None:
            query = query.where(Action.run_id == run_id)
        overdue = db.scalars(query.with_for_update(skip_locked=True)).all()
        for action in overdue:
            self._deny_for_timeout(db, action)
        return list(overdue)

    def expire_if_overdue(self, db: Session, action: Action) -> None:
        """Deny one pending action whose deadline has passed. Lock the action first."""
        if action.status is ActionStatus.pending and self._is_expired(action, self.clock.now()):
            self._deny_for_timeout(db, action)

    def cancel_pending(self, db: Session, run_id: int) -> list[Action]:
        """Cancel a run's pending actions (used when the run is stopped). Ones already past
        their deadline are denied for the timeout instead, as the trainee saw them expire."""
        self.expire_pending(db, run_id)
        pending = db.scalars(
            select(Action)
            .where(Action.run_id == run_id, Action.status == ActionStatus.pending)
            .with_for_update()
        ).all()
        for action in pending:
            action.status = ActionStatus.cancelled
            log.info("action %s cancelled: run %s stopped", action.id, run_id)
        return list(pending)

    # ------------------------------------------------------------ helpers

    def _is_expired(self, action: Action, now: datetime) -> bool:
        return now >= action.created_at + self.timeout

    def _deny_for_timeout(self, db: Session, action: Action) -> None:
        deadline = action.created_at + self.timeout
        self._record_decision(db, action, Verdict.timeout, user_id=None, now=deadline)
        action.status = ActionStatus.denied
        log.info("action %s denied automatically after %s", action.id, self.timeout)

    def _execute(self, action: Action, command: Command) -> None:
        try:
            # Keyed by action id: if this transaction fails to commit after the
            # target applied the command, a retry won't apply it a second time.
            command.execute(self.target, idempotency_key=f"action-{action.id}")
        except TargetError as exc:
            action.status = ActionStatus.failed
            log.warning("action %s (%s) failed on target: %s", action.id, action.command, exc)
        else:
            action.status = ActionStatus.executed
            log.info("action %s (%s) executed", action.id, action.command)

    def _record_decision(
        self,
        db: Session,
        action: Action,
        verdict: Verdict,
        user_id: str | None,
        now: datetime,
        reason: str | None = None,
    ) -> None:
        db.add(
            Decision(
                action_id=action.id,
                run_id=action.run_id,
                created_by=user_id,
                verdict=verdict,
                reason=reason,
                shown_at=action.created_at,
                decided_at=now,
                correct=None,  # the Referee grades it later
            )
        )
