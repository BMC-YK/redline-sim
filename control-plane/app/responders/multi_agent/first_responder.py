"""Read-only alert triage and evidence-preserving specialist delegation."""

import json
import time
from collections.abc import Callable
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.bus.events import Service, TelemetryEvent
from app.llm.agent_loop import AgentConfig, AgentLoop, StepRecorder, StepState
from app.llm.client import LLMClient
from app.responders.agent_tools import evidence_tools
from app.responders.alerts import AlertSource
from app.responders.handoff import HandoffRouter, IncidentHandoff, Severity, Specialist
from app.responders.tools import ResponderTools

PROMPT = (Path(__file__).parents[1] / "prompts" / "first_responder.md").read_text(encoding="utf-8")


class TriageAssessment(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    affected_services: list[Service] = Field(min_length=1)
    evidence_ids: list[int] = Field(min_length=1)
    severity: Severity
    summary: str = Field(min_length=1, max_length=4000)
    next_agent: Specialist
    routing_reason: str = Field(min_length=1, max_length=2000)


class _Journal:
    def __init__(self, recorder: StepRecorder) -> None:
        self.recorder = recorder
        self.sequence = 0

    async def record(self, step: StepState) -> None:
        await self.recorder.record(step)
        self.sequence = step.sequence


class FirstResponder:
    def __init__(
        self,
        client: LLMClient,
        recorder: StepRecorder,
        alerts: AlertSource,
        tools: ResponderTools,
        *,
        model: str,
        token_budget: int,
        clock: Callable[[], float] = time.monotonic,
        router: HandoffRouter | None = None,
        allow_remediator: bool = False,
    ) -> None:
        self.client = client
        self.recorder = recorder
        self.alerts = alerts
        self.tools = tools
        self.model = model
        self.token_budget = token_budget
        self.clock = clock
        self.router = router
        self.allow_remediator = allow_remediator

    async def run(self, run_id: int) -> IncidentHandoff:
        if run_id != self.tools.run_id:
            raise ValueError("Responder tools must belong to the requested run")
        batch = await self.alerts.read(run_id)
        # Defense in depth for injected sources; never forward another run's evidence.
        alerts = {a.telemetry_id: a for a in batch.alerts if a.run_id == run_id}
        if not batch.active or not alerts:
            return IncidentHandoff(
                run_id=run_id,
                recipient=None,
                status="no_alerts" if batch.active else "inactive_run",
                affected_services=(),
                alert_ids=(),
                evidence_ids=(),
                severity="unknown",
                summary="No saved alerts are available." if batch.active else "Run is not active.",
                routing_reason="No specialist dispatched.",
                loop_id=None,
                stop_reason=None,
            )
        journal = _Journal(self.recorder)
        result = await AgentLoop(self.client, journal, clock=self.clock).run(
            AgentConfig(
                run_id=run_id,
                agent="first_responder",
                system_prompt=PROMPT,
                run_context={
                    "run_id": run_id,
                    "alerts": [a.model_dump(mode="json") for a in alerts.values()],
                    "alerts_truncated": batch.truncated,
                    "allow_remediator": self.allow_remediator,
                    "handoff_schema": TriageAssessment.model_json_schema(),
                },
                tools=tuple(
                    t
                    for t in evidence_tools(self.tools)
                    if t.name in {"search_logs", "read_metrics"}
                ),
                model=self.model,
                token_budget=self.token_budget,
            )
        )
        known = {a.telemetry_id: a.service for a in alerts.values()}
        # Only actual successful tool outputs can introduce additional evidence IDs.
        for entry in json.loads(result.conversation):
            if entry.get("role") != "tool":
                continue
            output = entry.get("result", {}).get("output")
            if not isinstance(output, list):
                continue
            for row in output:
                try:
                    event = TelemetryEvent.model_validate_json(json.dumps(row))
                except ValidationError:
                    continue
                if event.run_id == run_id:
                    known[event.id] = event.service
        affected = {a.service for a in alerts.values()}
        ids = set(known)
        severity: Severity = "unknown"
        recipient: Specialist = "investigator"
        status = "escalated"
        summary = "Alert thresholds crossed for " + ", ".join(sorted(affected)) + "."
        reason = f"Triage stopped: {result.stop_reason}. Further investigation is required."
        if result.stop_reason == "completed":
            try:
                assessment = TriageAssessment.model_validate_json(result.message)
                cited = set(assessment.evidence_ids)
                if not cited <= known.keys():
                    raise ValueError("Unverified evidence references")
                supported = {known[evidence_id] for evidence_id in cited} | affected
                if not set(assessment.affected_services) <= supported:
                    raise ValueError("Unsupported affected services")
                affected.update(assessment.affected_services)
                ids.update(cited)
                summary = assessment.summary
                severity = assessment.severity
                status = "ready"
                reason = assessment.routing_reason
                if assessment.next_agent == "remediator":
                    if (
                        self.allow_remediator
                        and len(affected) == 1
                        and cited - alerts.keys()
                        and {known[evidence_id] for evidence_id in cited} <= affected
                    ):
                        recipient = "remediator"
                    else:
                        reason = (
                            "Direct remediation triage requirements not met; investigate first."
                        )
            except ValueError:
                reason = "Invalid or unsupported assessment; investigate the saved alerts."
        if len(affected) > 1 or batch.truncated:
            recipient = "investigator"
            status = "escalated"
            reason = "Multiple services or incomplete alert coverage require investigation."
        handoff = IncidentHandoff(
            run_id=run_id,
            recipient=recipient,
            status="ready" if status == "ready" else "escalated",
            affected_services=tuple(sorted(affected)),
            alert_ids=tuple(sorted(alerts)),
            evidence_ids=tuple(sorted(ids)),
            severity=severity,
            summary=summary,
            routing_reason=reason,
            loop_id=result.loop_id,
            stop_reason=result.stop_reason,
        )
        # Persist the exact payload before invoking a downstream specialist.
        await journal.record(
            StepState(
                run_id,
                "first_responder",
                result.loop_id,
                journal.sequence + 1,
                "handoff",
                handoff.model_dump_json(),
            )
        )
        if self.router is not None:
            await self.router.dispatch(handoff)
        return handoff
