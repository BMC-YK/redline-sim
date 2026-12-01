"""Typed incident handoffs shared by responder specialists."""

from collections.abc import Mapping
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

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


type Confidence = Literal["unknown", "low", "medium", "high"]


class RootCause(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, str_strip_whitespace=True)

    description: str = Field(min_length=1, max_length=2000)
    affected_services: tuple[Service, ...] = Field(min_length=1)
    evidence_ids: tuple[int, ...] = Field(min_length=1)


class InvestigationHandoff(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: int
    source: Literal["investigator"] = "investigator"
    recipient: Literal["remediator"] | None
    status: Literal["resolved", "inconclusive"]
    root_causes: tuple[RootCause, ...]
    affected_services: tuple[Service, ...]
    alert_ids: tuple[int, ...]
    prior_evidence_ids: tuple[int, ...]
    evidence_ids: tuple[int, ...]  # Read and verified during this investigation.
    confidence: Confidence
    reasoning: str
    unresolved_questions: tuple[str, ...]
    prior_loop_id: str | None
    loop_id: str
    stop_reason: StopReason


class InvestigationHandler(Protocol):
    async def handle_investigation(self, handoff: InvestigationHandoff) -> None: ...
