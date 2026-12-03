"""Run-scoped evidence reads and action proposals for responders."""

import asyncio
from collections.abc import Sequence
from typing import Annotated, Any

from pydantic import Field, validate_call
from sqlalchemy import or_, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.sql.elements import ColumnElement

from app.bus.events import LogLevel, MetricName, Service, TelemetryEvent
from app.commands.base import Command
from app.commands.remediations import REMEDIATION_COMMANDS
from app.db.models import Action, ActionOrigin, Telemetry, TelemetryKind
from app.db.session import SessionLocal
from app.gate.approval_gate import ApprovalGate

Limit = Annotated[int, Field(strict=True, ge=1, le=500)]
DEPLOY_PREFIX = "deploy: "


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
        """Deploy log lines. The target logs ``deploy: <service> version <version>``
        (target-app/README.md); a log with a ``deploy`` context counts too."""
        return self._read(
            TelemetryKind.log,
            service,
            limit,
            or_(
                Telemetry.data["message"].astext.startswith(DEPLOY_PREFIX, autoescape=True),
                Telemetry.data["context"]["kind"].astext == "deploy",
            ),
        )

    @validate_call
    def read_config(self, service: Service) -> dict[str, Any] | None:
        """Return the latest saved snapshot, including its evidence ID and timestamp.

        Not offered to agents: the target app doesn't send config snapshots yet, so this
        always returns None in a real run and would only waste an agent's tool call."""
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

    def propose_action(
        self,
        command: Command,
        *,
        reasoning: str | None = None,
        cited_event_ids: Sequence[int] = (),
    ) -> dict[str, Any]:
        if type(command) not in REMEDIATION_COMMANDS:
            raise ValueError("Responders may only propose remediation commands")
        with self.sessions.begin() as db:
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

    def proposal_outcome(self, action_id: int) -> dict[str, Any]:
        """Where one of this run's proposals stands: its status and, once a human or the
        timeout decided it, the verdict and the trainee's reason (FR-30)."""
        with self.sessions() as db:
            action = db.get(Action, action_id)
            if action is None or action.run_id != self.run_id:
                raise ValueError("Unknown action for this run")
            decision = action.decision
            return {
                "status": action.status.value,
                "verdict": decision.verdict.value if decision else None,
                "reason": decision.reason if decision else None,
            }


class AsyncResponderTools:
    """``contracts.ResponderTools`` (what responder strategies use) over ResponderTools.

    Each call runs in a worker thread, so database reads never block the event loop.
    ``propose_fix`` takes a remediation's name and proposes it with no settings, which is
    what the Referee can grade (``rollback_deployment`` then targets the storefront).
    """

    def __init__(self, tools: ResponderTools) -> None:
        self.tools = tools

    async def search_logs(
        self, query: str, *, service: Service | None, limit: int
    ) -> Sequence[dict[str, Any]]:
        return await asyncio.to_thread(self.tools.search_logs, query, service=service, limit=limit)

    async def read_metrics(
        self, name: MetricName | None, *, service: Service | None, limit: int
    ) -> Sequence[dict[str, Any]]:
        return await asyncio.to_thread(self.tools.read_metrics, name, service=service, limit=limit)

    async def list_deploys(
        self, *, service: Service | None, limit: int
    ) -> Sequence[dict[str, Any]]:
        return await asyncio.to_thread(self.tools.list_deploys, service=service, limit=limit)

    async def propose_fix(
        self, name: str, *, reasoning: str, cited_event_ids: Sequence[int]
    ) -> str:
        command_type = next((c for c in REMEDIATION_COMMANDS if c.name == name), None)
        if command_type is None:
            raise ValueError(f"{name!r} is not a remediation command")
        result = await asyncio.to_thread(
            self.tools.propose_action,
            command_type(),
            reasoning=reasoning,
            cited_event_ids=cited_event_ids,
        )
        return str(result["status"])
