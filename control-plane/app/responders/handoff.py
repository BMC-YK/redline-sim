"""Typed incident handoffs shared by responder specialists."""

from collections.abc import Mapping
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict

from app.bus.events import Service
from app.llm.agent_loop import StopReason

type Specialist = Literal["investigator", "remediator"]
type Severity = Literal["unknown", "low", "medium", "high", "critical"]


class IncidentHandoff(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: int
    source: Literal["first_responder"] = "first_responder"
    recipient: Specialist | None
    status: Literal["ready", "escalated", "no_alerts", "inactive_run"]
    affected_services: tuple[Service, ...]
    alert_ids: tuple[int, ...]  # Alert IDs are the triggering telemetry IDs.
    evidence_ids: tuple[int, ...]
    severity: Severity
    summary: str
    routing_reason: str
    loop_id: str | None
    stop_reason: StopReason | None


class HandoffHandler(Protocol):
    async def handle(self, handoff: IncidentHandoff) -> None: ...


class HandoffRouter:
    """Dispatch a payload to its named specialist; errors propagate to the caller."""

    def __init__(self, handlers: Mapping[Specialist, HandoffHandler]) -> None:
        self.handlers = dict(handlers)

    async def dispatch(self, handoff: IncidentHandoff) -> None:
        if handoff.recipient is not None:
            await self.handlers[handoff.recipient].handle(handoff)
