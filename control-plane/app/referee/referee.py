"""Restore scenario mutations through the gate and grade finished drills."""

import logging
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool

from app.db.models import RefereeRecord, RunMutation
from app.db.session import SessionLocal
from app.gate.approval_gate import ApprovalGate, lock_target_writes
from app.referee.health_probe import HealthProbe
from app.referee.scoring import score_run
from app.target.client import TargetError

log = logging.getLogger(__name__)


class JournalReferee:
    def __init__(
        self, gate: ApprovalGate, probe: HealthProbe, sessions: sessionmaker[Session] = SessionLocal
    ) -> None:
        self.gate = gate
        self.probe = probe
        self.sessions = sessions

    async def recovered(self, run_id: int) -> bool:
        result = await run_in_threadpool(self.probe.recovered, run_id)
        await run_in_threadpool(self._record_recovery, run_id, result)
        return result

    def _record_recovery(self, run_id: int, result: bool) -> None:
        with self.sessions.begin() as db:
            record = db.get(RefereeRecord, run_id, with_for_update=True)
            if record is not None and record.cutoff is None:
                record.recovered_before_restore = result

    async def quiesce(self, run_id: int) -> bool:
        return await run_in_threadpool(self.probe.quiescent, run_id)

    async def restore(self, run_id: int, owner: str) -> bool:
        return await run_in_threadpool(self._restore, run_id, owner)

    def _restore(self, run_id: int, owner: str) -> bool:
        # Serialize cleanup with dispatch. Commit each successful revert separately
        # so a crash leaves only genuinely uncertain operations to retry.
        with self.sessions() as db:
            sequences = list(
                db.scalars(
                    select(RunMutation.sequence)
                    .where(
                        RunMutation.run_id == run_id,
                        RunMutation.dispatched_at.is_not(None),
                        RunMutation.reverted_at.is_(None),
                    )
                    .order_by(RunMutation.sequence.desc())
                )
            )
        for sequence in sequences:
            try:
                with self.sessions.begin() as db:
                    self.gate.revert_scenario_mutation(db, run_id, owner, sequence)
            except TargetError:
                log.warning("Scenario revert unconfirmed for run %s sequence %s", run_id, sequence)
                return False

        with self.sessions.begin() as db:
            lock_target_writes(db, run_id)
            self.gate.require_cleanup_access(db, run_id, owner)
            outstanding = db.scalar(
                select(RunMutation.sequence)
                .where(
                    RunMutation.run_id == run_id,
                    RunMutation.dispatched_at.is_not(None),
                    RunMutation.reverted_at.is_(None),
                )
                .limit(1)
            )
            record = db.get(RefereeRecord, run_id)
            if outstanding is not None or record is None:
                return False
            report = self.probe.baseline(run_id)
            record.health = dict(report)  # kept even when unhealthy, for the debrief
            if not report["healthy"]:
                log.warning("Run %s: target not back at baseline: %s", run_id, report)
                return False
            record.baseline_verified_at = datetime.now(UTC)
        return True

    async def verify_reset(self, run_id: int | None) -> bool:
        return await run_in_threadpool(self._verify_reset, run_id)

    def _verify_reset(self, run_id: int | None) -> bool:
        report = self.probe.baseline(run_id)
        if run_id is not None:
            with self.sessions.begin() as db:
                record = db.get(RefereeRecord, run_id, with_for_update=True)
                if record is not None:
                    record.health = dict(report)
        if not report["healthy"]:
            log.warning("Target not back at baseline after a reset: %s", report)
        return report["healthy"]

    async def grade(self, run_id: int) -> bool:
        """Retry grading independently of the run's environment reservation."""
        return await run_in_threadpool(self._grade, run_id)

    def _grade(self, run_id: int) -> bool:
        with self.sessions.begin() as db:
            return score_run(db, run_id)
