"""Read persisted alert evidence after the Runner's initial bus notification."""

import asyncio
from dataclasses import dataclass
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.bus.alert_detector import build_alert
from app.bus.events import AlertEvent, TelemetryEvent
from app.db.models import Run, RunStatus, Telemetry
from app.db.session import SessionLocal


@dataclass(frozen=True)
class AlertBatch:
    active: bool
    alerts: tuple[AlertEvent, ...] = ()
    truncated: bool = False


class AlertSource(Protocol):
    async def read(self, run_id: int) -> AlertBatch: ...


class DatabaseAlertSource:
    def __init__(self, sessions: sessionmaker[Session] = SessionLocal) -> None:
        self.sessions = sessions

    async def read(self, run_id: int) -> AlertBatch:
        return await asyncio.to_thread(self._read, run_id)

    def _read(self, run_id: int) -> AlertBatch:
        with self.sessions() as db:
            if db.scalar(select(Run.status).where(Run.id == run_id)) is not RunStatus.running:
                return AlertBatch(active=False)
            rows = list(
                db.scalars(
                    select(Telemetry)
                    .where(Telemetry.run_id == run_id, Telemetry.alert_threshold.is_not(None))
                    .order_by(Telemetry.id.desc())
                    .limit(129)
                )
            )
            alerts = []
            for row in rows[:128]:
                event = TelemetryEvent.model_validate(
                    {
                        "id": row.id,
                        "run_id": row.run_id,
                        "service": row.service,
                        "recorded_at": row.recorded_at,
                        "data": {**row.data, "kind": row.kind.value},
                    }
                )
                assert row.alert_threshold is not None
                alerts.append(build_alert(event, row.alert_threshold))
            return AlertBatch(True, tuple(alerts), truncated=len(rows) > 128)
