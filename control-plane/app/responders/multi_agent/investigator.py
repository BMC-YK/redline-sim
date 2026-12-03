"""Read-only investigation of a First Responder handoff."""

import json
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.bus.events import TelemetryEvent
from app.llm.agent_loop import MAX_TOOL_CALLS, AgentConfig, AgentLoop, StepRecorder, StepState
from app.llm.client import LLMClient
from app.responders.agent_tools import evidence_tools
from app.responders.handoff import (
    Attempt,
    Confidence,
    IncidentHandoff,
    InvestigationHandler,
    InvestigationHandoff,
    RootCause,
)
from app.responders.tools import ResponderTools

PROMPT = (Path(__file__).parents[1] / "prompts" / "investigator.md").read_text(encoding="utf-8")
READ_TOOLS = frozenset({"search_logs", "read_metrics", "list_deploys", "read_config"})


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

    async def handle(self, handoff: IncidentHandoff) -> None:
        """Implement RL-42's HandoffHandler for registration with HandoffRouter."""
        await self.run(handoff)

    async def run(
        self, handoff: IncidentHandoff, previous_attempts: Sequence[Attempt] = ()
    ) -> InvestigationHandoff:
        """``previous_attempts``: fixes already tried this run and what happened to them."""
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
                    **({"previous_attempts": list(previous_attempts)} if previous_attempts else {}),
                },
                tools=tuple(tool for tool in evidence_tools(self.tools) if tool.name in READ_TOOLS),
                model=self.model,
                token_budget=self.token_budget,
                max_tool_calls=self.max_tool_calls,
            )
        )
        known: dict[int, TelemetryEvent] = {}
        for entry in json.loads(result.conversation):
            if entry.get("role") != "tool" or entry.get("name") not in READ_TOOLS:
                continue
            output = entry.get("result", {}).get("output")
            rows = output if isinstance(output, list) else [output]
            for row in rows:
                try:
                    event = TelemetryEvent.model_validate_json(json.dumps(row))
                except ValidationError:
                    continue
                if event.run_id == handoff.run_id:
                    known[event.id] = event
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
                for cause in assessment.root_causes:
                    if not set(cause.evidence_ids) <= known.keys() | prior:
                        raise ValueError("Unverified evidence references")
                    read = set(cause.evidence_ids) & known.keys()
                    supported = {known[event_id].service for event_id in read}
                    if set(cause.evidence_ids) & prior:
                        # Triage checked these against the services it reported.
                        supported |= set(handoff.affected_services)
                    if not set(cause.affected_services) <= supported:
                        raise ValueError("Unsupported affected services")
                reasoning = assessment.reasoning
                questions = assessment.unresolved_questions
                covered = {s for cause in assessment.root_causes for s in cause.affected_services}
                if not set(handoff.affected_services) <= covered:
                    questions += ("Some affected services remain unexplained.",)
                if (
                    assessment.status == "resolved"
                    and assessment.root_causes
                    and assessment.confidence in {"medium", "high"}
                    and not questions
                ):
                    causes = assessment.root_causes
                    confidence = assessment.confidence
                else:
                    confidence = "low" if assessment.confidence != "unknown" else "unknown"
                    questions = questions or ("Insufficient evidence for a supported root cause.",)
            except ValueError:
                reasoning = "Invalid or unsupported investigation output; no diagnosis confirmed."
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
            )
        )
        if payload.recipient is not None and self.remediator is not None:
            await self.remediator.handle_investigation(payload)
        return payload
