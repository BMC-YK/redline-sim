"""Persist scenario command intent before any target mutation."""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

from app.db.models import RefereeRecord, RunMutation, RunReservation
from app.scenarios.factory import build_commands
from app.scenarios.spec import ScenarioDefinition


def initialize(db: Session, run_id: int, spec: ScenarioDefinition) -> int:
    db.add(RefereeRecord(run_id=run_id, answer_key=spec.answer_key.model_dump(mode="json")))
    commands = build_commands(spec)
    for sequence, command in enumerate(commands):
        db.add(
            RunMutation(
                run_id=run_id, sequence=sequence, command=command.name, settings=command.settings
            )
        )
    return len(commands)


def operation_id(run_id: int, sequence: int, operation: str) -> str:
    return f"rl28:{run_id}:{sequence}:{operation}"


def parse_operation_id(value: str) -> tuple[int, int, str] | None:
    """The (run_id, sequence, operation) inside an ``operation_id``, or None if it isn't one.

    Kept next to ``operation_id`` so the two change together (D4 reads the run id from it).
    """
    parts = value.split(":")
    if len(parts) != 4 or parts[0] != "rl28" or not (parts[1].isdigit() and parts[2].isdigit()):
        return None
    return int(parts[1]), int(parts[2]), parts[3]


def can_dispatch(db: Session, run_id: int, owner: str, *, lock: bool = False) -> bool:
    lease = db.get(RunReservation, 1, with_for_update=lock, populate_existing=True)
    return (
        lease is not None
        and lease.run_id == run_id
        and lease.owner == owner
        and lease.phase == "starting"
        and lease.outcome is None
        and lease.deadline is not None
        and lease.deadline > datetime.now(UTC)
    )


def mark_dispatched(
    db: Session, run_id: int, owner: str, sequence: int
) -> tuple[str, dict[str, Any]] | None:
    if not can_dispatch(db, run_id, owner, lock=True):
        return None
    item = db.get(RunMutation, (run_id, sequence), with_for_update=True)
    if item is None or item.dispatched_at is not None:
        raise RuntimeError("Missing or already dispatched scenario command")
    item.dispatched_at = datetime.now(UTC)
    return item.command, dict(item.settings)


def freeze_cutoff(db: Session, run_id: int) -> None:
    record = db.get(RefereeRecord, run_id)
    if record is not None and record.cutoff is None:
        record.cutoff = datetime.now(UTC)
