"""Read-only investigation of a First Responder handoff."""

import json
import logging
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.bus.events import Service, TelemetryEvent
from app.llm.agent_loop import MAX_TOOL_CALLS, AgentConfig, AgentLoop, StepRecorder, StepState
from app.llm.client import LLMClient
from app.responders.agent_tools import FIX_CATALOG, evidence_rows, evidence_tools
from app.responders.handoff import (
    Attempt,
    Confidence,
    EarlierLook,
    IncidentHandoff,
    InvestigationHandler,
    InvestigationHandoff,
    RootCause,
)
from app.responders.tools import ResponderTools

PROMPT = (Path(__file__).parents[1] / "prompts" / "investigator.md").read_text(encoding="utf-8")
log = logging.getLogger(__name__)
READ_TOOLS = frozenset({"service_overview", "search_logs", "read_metrics", "list_deploys"})


# Who calls whom: Storefront calls Orders, and Orders calls Inventory. A fault in a
# dependency explains the services that call it.
CALLERS: dict[Service, frozenset[Service]] = {
    "orders": frozenset({"storefront"}),
    "inventory": frozenset({"orders"}),
}


def explained(covered: set[Service]) -> set[Service]:
    """The causes' services plus every service upstream of them."""
    found = set(covered)
    frontier = list(covered)
    while frontier:
        for caller in CALLERS.get(frontier.pop(), frozenset()):
            if caller not in found:
                found.add(caller)
                frontier.append(caller)
    return found


def _supported(
    cause: RootCause,
    known: dict[int, TelemetryEvent],
    prior: set[int],
    triaged: Sequence[Service],
) -> RootCause | None:
    """The cause cut down to verified evidence and the services it supports, or None."""
    ids = tuple(i for i in dict.fromkeys(cause.evidence_ids) if i in known or i in prior)
    supported = {known[i].service for i in ids if i in known}
    if any(i in prior for i in ids):
        supported |= set(triaged)  # triage checked these against the services it reported
    services = tuple(s for s in cause.affected_services if s in supported)
    if not ids or not services:
        return None
    return cause.model_copy(update={"evidence_ids": ids, "affected_services": services})


class InvestigationAssessment(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    status: Literal["resolved", "inconclusive"]
    root_causes: tuple[RootCause, ...]
    confidence: Confidence
    reasoning: str = Field(min_length=1, max_length=4000)
    unresolved_questions: tuple[str, ...]


class _Journal:
    def __init__(self, recorder: StepRecorder) -> None:
        self.recorder = recorder
        self.sequence = 0

    async def record(self, step: StepState) -> None:
        await self.recorder.record(step)
        self.sequence = step.sequence


class Investigator:
    def __init__(
        self,
        client: LLMClient,
        recorder: StepRecorder,
        tools: ResponderTools,
        *,
        model: str,
        token_budget: int,
        clock: Callable[[], float] = time.monotonic,
        max_tool_calls: int = MAX_TOOL_CALLS,
        remediator: InvestigationHandler | None = None,
    ) -> None:
        self.client = client
        self.recorder = recorder
        self.tools = tools
        self.model = model
        self.token_budget = token_budget
        self.clock = clock
        self.max_tool_calls = max_tool_calls
        self.remediator = remediator
        self.evidence_read: tuple[TelemetryEvent, ...] = ()  # this run's reads, set by run()

    async def handle(self, handoff: IncidentHandoff) -> None:
        """Implement RL-42's HandoffHandler for registration with HandoffRouter."""
        await self.run(handoff)

    async def run(
        self,
        handoff: IncidentHandoff,
        previous_attempts: Sequence[Attempt] = (),
        earlier_looks: Sequence[EarlierLook] = (),
    ) -> InvestigationHandoff:
        """``previous_attempts``: fixes already tried this run and what happened to them.
        ``earlier_looks``: investigations this run that found no supported cause; their
        reads count as evidence here too."""
        if handoff.run_id != self.tools.run_id:
            raise ValueError("Responder tools must belong to the handoff run")
        if handoff.recipient != "investigator" or handoff.status not in {"ready", "escalated"}:
            raise ValueError("Expected an active handoff addressed to investigator")
        journal = _Journal(self.recorder)
        result = await AgentLoop(self.client, journal, clock=self.clock).run(
            AgentConfig(
                run_id=handoff.run_id,
                agent="investigator",
                system_prompt=PROMPT,
                run_context={
                    "handoff": handoff.model_dump(mode="json"),
                    "investigation_schema": InvestigationAssessment.model_json_schema(),
                    "fix_catalog": FIX_CATALOG,
                    **({"previous_attempts": list(previous_attempts)} if previous_attempts else {}),
                    **({"earlier_looks": list(earlier_looks)} if earlier_looks else {}),
                },
                tools=tuple(tool for tool in evidence_tools(self.tools) if tool.name in READ_TOOLS),
                model=self.model,
                token_budget=self.token_budget,
                max_tool_calls=self.max_tool_calls,
            )
        )
        known: dict[int, TelemetryEvent] = {}
        # What triage and earlier looks read this run is evidence here too.
        carried = [*handoff.evidence, *(row for look in earlier_looks for row in look["evidence"])]
        for row in carried:
            try:
                # JSON round trip: the model is strict, and timestamps arrive as text.
                earlier = TelemetryEvent.model_validate_json(json.dumps(row))
            except ValidationError:
                continue
            if earlier.run_id == handoff.run_id:
                known[earlier.id] = earlier
        for entry in json.loads(result.conversation):
            if entry.get("role") != "tool" or entry.get("name") not in READ_TOOLS:
                continue
            for row in evidence_rows(entry.get("result", {}).get("output")):
                try:
                    event = TelemetryEvent.model_validate_json(json.dumps(row))
                except ValidationError:
                    continue
                if event.run_id == handoff.run_id:
                    known[event.id] = event
        self.evidence_read = tuple(known.values())
        # Evidence the First Responder verified for this run can be cited without re-reading
        # it: a newer page of results may no longer include it.
        prior = set(handoff.evidence_ids)
        causes: tuple[RootCause, ...] = ()
        confidence: Confidence = "unknown"
        reasoning = f"Investigation stopped: {result.stop_reason}. No diagnosis confirmed."
        questions: tuple[str, ...] = ("Further investigation is required.",)
        if result.stop_reason == "completed":
            try:
                assessment = InvestigationAssessment.model_validate_json(result.message)
                # Keep what the evidence supports instead of discarding the whole
                # investigation over one stray citation or service.
                kept = tuple(
                    cause
                    for cause in (
                        _supported(c, known, prior, handoff.affected_services)
                        for c in assessment.root_causes
                    )
                    if cause is not None
                )
                reasoning = assessment.reasoning
                questions = assessment.unresolved_questions
                if assessment.root_causes and not kept:
                    questions += ("No cause was backed by evidence read in this run.",)
                covered = {s for cause in kept for s in cause.affected_services}
                if not set(handoff.affected_services) <= explained(covered):
                    questions += ("Some affected services remain unexplained.",)
                if (
                    assessment.status == "resolved"
                    and kept
                    and assessment.confidence in {"medium", "high"}
                    and not questions
                ):
                    causes = kept
                    confidence = assessment.confidence
                else:
                    confidence = "low" if assessment.confidence != "unknown" else "unknown"
                    questions = questions or ("Insufficient evidence for a supported root cause.",)
            except ValueError:
                reasoning = "Invalid or unsupported investigation output; no diagnosis confirmed."
        # Why an investigation stopped short is the question when a run ends without a fix.
        log.log(
            logging.INFO if causes else logging.WARNING,
            "Run %s: investigation %s (confidence=%s, causes kept=%d): %s",
            handoff.run_id,
            "resolved" if causes else "inconclusive",
            confidence,
            len(causes),
            (questions[0] if questions and not causes else reasoning)[:300],
        )
        affected = set(handoff.affected_services)
        for cause in causes:
            affected.update(cause.affected_services)
        payload = InvestigationHandoff(
            run_id=handoff.run_id,
            recipient="remediator" if causes else None,
            status="resolved" if causes else "inconclusive",
            root_causes=causes,
            affected_services=tuple(sorted(affected)),
            alert_ids=handoff.alert_ids,
            prior_evidence_ids=handoff.evidence_ids,
            evidence_ids=tuple(sorted(known.keys() | prior)),
            confidence=confidence,
            reasoning=reasoning,
            unresolved_questions=questions,
            prior_loop_id=handoff.loop_id,
            loop_id=result.loop_id,
            stop_reason=result.stop_reason,
        )
        await journal.record(
            StepState(
                handoff.run_id,
                "investigator",
                result.loop_id,
                journal.sequence + 1,
                "handoff",
                payload.model_dump_json(),
                summary=payload.recipient or "none",
            )
        )
        if payload.recipient is not None and self.remediator is not None:
            await self.remediator.handle_investigation(payload)
        return payload
