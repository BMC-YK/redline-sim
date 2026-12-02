"""Run-scoped evidence reads and action proposals for responders."""

from collections.abc import Sequence
from typing import Annotated, Any, Literal, overload

from pydantic import Field, validate_call
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.sql.elements import ColumnElement

from app.bus.events import LogLevel, MetricName, Service, TelemetryEvent
from app.commands.base import Command
from app.commands.remediations import REMEDIATION_COMMANDS
from app.db.models import Action, ActionOrigin, Run, RunStatus, Telemetry, TelemetryKind
from app.db.session import SessionLocal
from app.gate.approval_gate import ApprovalGate, lock_target_writes

Limit = Annotated[int, Field(strict=True, ge=1, le=500)]


class ResponderTools:
    def __init__(
        self,
        run_id: int,
        gate: ApprovalGate,
        sessions: sessionmaker[Session] = SessionLocal,
    ) -> None:
        self.run_id = run_id
        self.gate = gate
        self.sessions = sessions

    @validate_call
    def search_logs(
        self,
        query: str = "",
        *,
        service: Service | None = None,
        level: LogLevel | None = None,
        limit: Limit = 100,
    ) -> list[dict[str, Any]]:
        filters = [Telemetry.data["message"].astext.icontains(query, autoescape=True)]
        if level is not None:
            filters.append(Telemetry.data["level"].astext == level)
        return self._read(TelemetryKind.log, service, limit, *filters)

    @validate_call
    def read_metrics(
        self,
        name: MetricName | None = None,
        *,
        service: Service | None = None,
        limit: Limit = 100,
    ) -> list[dict[str, Any]]:
        filters = [] if name is None else [Telemetry.data["name"].astext == name]
        return self._read(TelemetryKind.metric, service, limit, *filters)

    @validate_call
    def list_deploys(
        self, *, service: Service | None = None, limit: Limit = 100
    ) -> list[dict[str, Any]]:
        return self._read(
            TelemetryKind.log, service, limit, Telemetry.data["context"]["kind"].astext == "deploy"
        )

    @validate_call
    def read_config(self, service: Service) -> dict[str, Any] | None:
        """Return the latest saved snapshot, including its evidence ID and timestamp."""
        rows = self._read(
            TelemetryKind.log, service, 1, Telemetry.data["context"]["kind"].astext == "config"
        )
        return rows[0] if rows else None

    def _read(
        self,
        kind: TelemetryKind,
        service: Service | None,
        limit: int,
        *filters: ColumnElement[bool],
    ) -> list[dict[str, Any]]:
        query = select(Telemetry).where(
            Telemetry.run_id == self.run_id, Telemetry.kind == kind, *filters
        )
        if service is not None:
            query = query.where(Telemetry.service == service)
        query = query.order_by(Telemetry.recorded_at.desc(), Telemetry.id.desc()).limit(limit)
        with self.sessions() as db:
            return [
                TelemetryEvent.model_validate(
                    {
                        "id": row.id,
                        "run_id": row.run_id,
                        "service": row.service,
                        "recorded_at": row.recorded_at,
                        "data": {**row.data, "kind": row.kind.value},
                    }
                ).model_dump(mode="json")
                for row in db.scalars(query)
            ]

    @overload
    def propose_action(
        self,
        command: Command,
        *,
        reasoning: str | None = None,
        cited_event_ids: Sequence[int] = (),
        deduplicate: Literal[False] = False,
    ) -> dict[str, Any]: ...

    @overload
    def propose_action(
        self,
        command: Command,
        *,
        reasoning: str | None = None,
        cited_event_ids: Sequence[int] = (),
        deduplicate: Literal[True],
    ) -> dict[str, Any] | None: ...

    def propose_action(
        self,
        command: Command,
        *,
        reasoning: str | None = None,
        cited_event_ids: Sequence[int] = (),
        deduplicate: bool = False,
    ) -> dict[str, Any] | None:
        if type(command) not in REMEDIATION_COMMANDS:
            raise ValueError("Responders may only propose remediation commands")
        with self.sessions.begin() as db:
            if deduplicate:
                lock_target_writes(db, self.run_id)
                run = db.get(Run, self.run_id, populate_existing=True, with_for_update=True)
                if run is None or run.status is not RunStatus.running:
                    return None
            if cited_event_ids:
                found = set(
                    db.scalars(
                        select(Telemetry.id).where(
                            Telemetry.run_id == self.run_id, Telemetry.id.in_(cited_event_ids)
                        )
                    )
                )
                if found != set(cited_event_ids):
                    raise ValueError("Citations must refer to telemetry from this run")
            if deduplicate:
                prior_settings = db.scalars(
                    select(Action.settings).where(
                        Action.run_id == self.run_id,
                        Action.origin == ActionOrigin.agent,
                        Action.command == command.name,
                    )
                )
                if any(settings == command.settings for settings in prior_settings):
                    return None
            action = self.gate.submit(
                db,
                self.run_id,
                command,
                ActionOrigin.agent,
                reasoning=reasoning,
                cited_event_ids=cited_event_ids,
            )
            result = {
                "id": action.id,
                "command": action.command,
                "risk": action.risk.value,
                "status": action.status.value,
            }
        return result
