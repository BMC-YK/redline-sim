"""Durable reservation and lifecycle state for the shared environment."""

import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Literal

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.db.models import (
    ApprovalPolicy,
    RefereeRecord,
    Responder,
    Run,
    RunMode,
    RunMutation,
    RunReservation,
    RunStatus,
    ScenarioSpec,
)
from app.db.session import SessionLocal
from app.gate.approval_gate import lock_target_writes
from app.referee.diagnosis import saved_diagnosis
from app.referee.journal import freeze_cutoff, initialize
from app.responders.budgets import default_tool_calls_cap
from app.responders.contracts import ResponderResult
from app.scenarios.spec import ScenarioDefinition

log = logging.getLogger(__name__)

RESET_OWNER = "environment-reset"


class EnvironmentBusy(Exception):
    pass


class ScenarioUnavailable(Exception):
    pass


class RecoveryRequired(Exception):
    """The run's cleanup failed and needs an operator to recover it."""


def reservation(db: Session, *, lock: bool = False) -> RunReservation | None:
    query = select(RunReservation).where(RunReservation.slot == 1)
    return db.scalar(query.with_for_update() if lock else query)


def active_run_id(user_id: str) -> int | None:
    with SessionLocal() as db:
        return db.scalar(
            select(Run.id)
            .join(RunReservation, RunReservation.run_id == Run.id)
            .where(RunReservation.slot == 1, Run.created_by == user_id)
        )


def claim(
    spec_id: int,
    user_id: str,
    responder: Responder,
    seed: int,
    owner: str,
    timeout: float,
    *,
    mode: RunMode = RunMode.training,
    approval_policy: ApprovalPolicy = ApprovalPolicy.manual,
    benchmark_id: int | None = None,
    tool_calls_cap: int | None | Literal["default"] = "default",
) -> tuple[int, int, datetime]:
    with SessionLocal.begin() as db:
        db.execute(insert(RunReservation).values(slot=1).on_conflict_do_nothing())
        lease = reservation(db, lock=True)
        assert lease is not None
        if lease.run_id is not None or lease.phase == "resetting":
            raise EnvironmentBusy
        spec = db.get(ScenarioSpec, spec_id)
        if spec is None or not spec.validated:
            raise ScenarioUnavailable
        definition = ScenarioDefinition.model_validate(
            {field: getattr(spec, field) for field in ScenarioDefinition.model_fields}
        )
        now = datetime.now(UTC)
        run = Run(
            spec_id=spec_id,
            benchmark_id=benchmark_id,
            created_by=user_id,
            responder=responder,
            seed=seed,
            mode=mode,
            approval_policy=approval_policy,
            started_at=now,
            tool_calls_cap=default_tool_calls_cap(responder)
            if tool_calls_cap == "default"
            else tool_calls_cap,
        )
        db.add(run)
        db.flush()
        command_count = initialize(db, run.id, definition)
        deadline = now + timedelta(seconds=timeout)
        lease.run_id = run.id
        lease.owner = owner
        lease.deadline = deadline
        lease.phase = "starting"
        return run.id, command_count, deadline


def state(run_id: int, user_id: str, owner: str, *, stop: bool = False) -> dict[str, object] | None:
    with SessionLocal.begin() as db:
        if stop:
            lease = reservation(db, lock=True)
            run = db.get(Run, run_id)
            if run is None or run.created_by != user_id:
                return None
        else:
            row = db.execute(
                select(Run, RunReservation)
                .outerjoin(RunReservation, RunReservation.run_id == Run.id)
                .where(Run.id == run_id, Run.created_by == user_id)
            ).one_or_none()
            if row is None:
                return None
            run, lease = row
        phase = run.status.value
        deadline = None
        if lease is not None and lease.run_id == run_id:
            deadline = lease.deadline
            if stop and lease.outcome is None:
                lease.outcome = RunStatus.stopped.value
                if lease.owner == owner:
                    lease.phase = "stopping"
            phase = lease.phase if lease.owner == owner else "recovery_required"
        return {
            "id": run.id,
            "status": run.status,
            "phase": phase,
            "deadline": deadline,
            "title": run.spec.title,
            "responder": run.responder,
            "diagnosis": saved_diagnosis(run),
        }


def owned(db: Session, run_id: int, owner: str) -> RunReservation:
    lease = reservation(db, lock=True)
    if lease is None or lease.run_id != run_id or lease.owner != owner:
        raise EnvironmentBusy("Runner no longer owns the environment")
    return lease


def stopping(run_id: int, owner: str, *, running: bool = False) -> bool:
    with SessionLocal.begin() as db:
        lease = owned(db, run_id, owner)
        if lease.outcome is not None:
            return True
        if lease.deadline is not None and datetime.now(UTC) >= lease.deadline:
            lease.outcome = RunStatus.timed_out.value
            lease.phase = "stopping"
            return True
        if running:
            lease.phase = "running"
        return False


def begin_cleanup(run_id: int, owner: str, outcome: RunStatus) -> None:
    with SessionLocal.begin() as db:
        lease = owned(db, run_id, owner)
        lease.outcome = lease.outcome or outcome.value
        lease.phase = "cleaning"
        freeze_cutoff(db, run_id)


def require_recovery(run_id: int, owner: str) -> None:
    with SessionLocal.begin() as db:
        lease = reservation(db, lock=True)
        # A reset or a recovery that took the reservation away has nothing left to mark.
        if lease is not None and lease.run_id == run_id and lease.owner == owner:
            lease.phase = "recovery_required"


def record_result(run_id: int, owner: str, result: ResponderResult) -> None:
    """Keep what the responder reported: its diagnosis, tool calls and LLM cost."""
    log.log(
        logging.INFO if result.status == "finished" else logging.WARNING,
        "Run %s: responder %s (%s) after %d tool calls and %d model calls",
        run_id,
        result.status,
        result.reason or "-",
        result.tool_calls,
        len(result.calls),
    )
    with SessionLocal.begin() as db:
        lease = owned(db, run_id, owner)
        if lease.phase != "running" or lease.outcome is not None:
            return
        run = db.get(Run, run_id)
        if run is None or run.status is not RunStatus.running:
            return
        if result.diagnosis and result.diagnosis.strip():
            run.responder_diagnosis = result.diagnosis.strip()
        run.responder_tool_calls = result.tool_calls
        run.responder_cost_usd = sum(
            (call.estimated_cost_usd for call in result.calls if call.estimated_cost_usd),
            Decimal(0),
        )


def finish(run_id: int, owner: str) -> None:
    with SessionLocal.begin() as db:
        lease = owned(db, run_id, owner)
        run = db.get(Run, run_id)
        assert run is not None and lease.outcome is not None
        record = db.get(RefereeRecord, run_id)
        if record is None or record.baseline_verified_at is None:
            raise EnvironmentBusy("Baseline has not been verified")
        run.status = RunStatus(lease.outcome)
        run.ended_at = datetime.now(UTC)
        release(lease)


def release(lease: RunReservation) -> None:
    lease.run_id = None
    lease.owner = None
    lease.deadline = None
    lease.outcome = None
    lease.phase = "idle"


def take_for_reset() -> int | None:
    """Start an environment reset (POST /environment/reset) and return the run it ends, if any.

    The reservation moves to the reset in phase "resetting": the run's Runner and Gate can no
    longer write to the target, and no new run can claim the environment until
    ``finish_reset``. A reset that fails part-way leaves it that way; resetting again finishes.
    """
    with SessionLocal() as db:
        lease = reservation(db)
        run_id = lease.run_id if lease is not None else None
    with SessionLocal.begin() as db:
        if run_id is not None:
            lock_target_writes(db, run_id)  # waits for a Gate write already in progress
        db.execute(insert(RunReservation).values(slot=1).on_conflict_do_nothing())
        lease = reservation(db, lock=True)
        assert lease is not None
        if lease.run_id != run_id:
            raise EnvironmentBusy("The reservation changed during the reset; try again")
        if run_id is not None:
            lease.outcome = lease.outcome or RunStatus.unresolved.value
            freeze_cutoff(db, run_id)
        lease.owner = RESET_OWNER
        lease.phase = "resetting"
        return run_id


def finish_reset(run_id: int | None) -> None:
    """After the target is reset: end the run, if any, and release the reservation."""
    with SessionLocal.begin() as db:
        lease = reservation(db, lock=True)
        if lease is None or lease.run_id != run_id or lease.owner != RESET_OWNER:
            raise EnvironmentBusy("The reservation changed during the reset; try again")
        if run_id is not None:
            run = db.get(Run, run_id)
            assert run is not None and lease.outcome is not None
            now = datetime.now(UTC)
            run.status = RunStatus(lease.outcome)
            run.ended_at = now
            # The target reset reverted everything the run applied.
            db.execute(
                update(RunMutation)
                .where(
                    RunMutation.run_id == run_id,
                    RunMutation.dispatched_at.is_not(None),
                    RunMutation.reverted_at.is_(None),
                )
                .values(reverted_at=now)
            )
        release(lease)


# None while the run is still active. Its final status once finished. Raises
# RecoveryRequired if cleanup failed and needs an operator, so a caller
# polling for completion (e.g. the benchmark runner) does not wait forever.
def outcome(run_id: int) -> RunStatus | None:
    with SessionLocal() as db:
        run = db.get(Run, run_id)
        assert run is not None
        if run.status is not RunStatus.running:
            return run.status
        lease = reservation(db)
        if lease is not None and lease.run_id == run_id and lease.phase == "recovery_required":
            raise RecoveryRequired(run_id)
        return None


# Raises RecoveryRequired if the slot is held by a run whose cleanup failed.
# A caller waiting out EnvironmentBusy (e.g. the benchmark runner) uses this
# to give up instead of retrying against a slot only an operator can free.
def raise_if_recovery_required() -> None:
    with SessionLocal() as db:
        lease = reservation(db)
        if lease is not None and lease.run_id is not None and lease.phase == "recovery_required":
            raise RecoveryRequired(lease.run_id)


def take_for_recovery(run_id: int, expected_owner: str, new_owner: str) -> None:
    with SessionLocal.begin() as db:
        lock_target_writes(db, run_id)
        lease = owned(db, run_id, expected_owner)
        if expected_owner == new_owner and lease.phase != "recovery_required":
            raise EnvironmentBusy("Recovery is already in progress or the run is active")
        lease.owner = new_owner
        lease.outcome = lease.outcome or RunStatus.unresolved.value
        lease.phase = "cleaning"
        freeze_cutoff(db, run_id)
