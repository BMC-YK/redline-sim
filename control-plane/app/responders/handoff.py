"""Typed incident handoffs shared by responder specialists."""

from collections.abc import Mapping
from typing import Any, Literal, NotRequired, Protocol, TypedDict

from pydantic import BaseModel, ConfigDict, Field

from app.bus.events import Service
from app.llm.agent_loop import StopReason

# The Remediator only acts on a completed investigation, so triage always hands off to the
# Investigator.
type Specialist = Literal["investigator"]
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
    # The events triage read (TelemetryEvent JSON), so the Investigator starts from them
    # instead of spending reads to find them again.
    evidence: tuple[dict[str, Any], ...] = ()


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
    evidence_ids: tuple[int, ...]  # Verified: read in this investigation or by triage.
    confidence: Confidence
    reasoning: str
    unresolved_questions: tuple[str, ...]
    prior_loop_id: str | None
    loop_id: str
    stop_reason: StopReason


class InvestigationHandler(Protocol):
    async def handle_investigation(self, handoff: InvestigationHandoff) -> None: ...


class EarlierLook(TypedDict):
    """An investigation earlier this run that found no supported cause. The next one starts
    from what it read and what it still had open, instead of from scratch."""

    reasoning: str
    open_questions: list[str]
    evidence: list[dict[str, Any]]  # the events it read (TelemetryEvent JSON); citable again


class Attempt(TypedDict):
    """A fix the team already tried this run, fed back to the next cycle (FR-30)."""

    command: str
    # denied / timed_out: the trainee (or the 20 s timeout) said no; executed: it ran, but the
    # system is still unhealthy; failed: the target call failed; cancelled: the run stopped.
    outcome: Literal["denied", "timed_out", "executed", "failed", "cancelled"]
    reason: NotRequired[str | None]  # the trainee's deny reason, if any
