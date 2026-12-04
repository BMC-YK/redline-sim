"""Investigation-to-proposal runner using the Approval Gate exclusively."""

import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.commands.remediations import REMEDIES
from app.db.models import ActionStatus
from app.llm.agent_loop import (
    MAX_TOOL_CALLS,
    AgentConfig,
    AgentLoop,
    StepRecorder,
    StepState,
    StopReason,
)
from app.llm.client import LLMClient
from app.responders.agent_tools import evidence_tools
from app.responders.handoff import Attempt, InvestigationHandoff
from app.responders.remediation_tools import ProposalResult, ProposalSession
from app.responders.tools import ResponderTools

PROMPT = (Path(__file__).parents[1] / "prompts" / "remediator.md").read_text(encoding="utf-8")


class RemediationResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: int
    status: Literal["pending_approval", "executed", "escalated", "inconclusive"]
    proposals: tuple[ProposalResult, ...]
    reasoning: str
    prior_loop_id: str
    loop_id: str | None
    stop_reason: StopReason | None


class RemediationSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    reasoning: str = Field(min_length=1, max_length=4000)


class _Journal:
    def __init__(self, recorder: StepRecorder) -> None:
        self.recorder = recorder
        self.sequence = 0

    async def record(self, step: StepState) -> None:
        await self.recorder.record(step)
        self.sequence = step.sequence


class Remediator:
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
    ) -> None:
        self.client = client
        self.recorder = recorder
        self.tools = tools
        self.model = model
        self.token_budget = token_budget
        self.clock = clock
        self.max_tool_calls = max_tool_calls

    async def handle_investigation(self, handoff: InvestigationHandoff) -> None:
        await self.run(handoff)

    async def run(
        self, handoff: InvestigationHandoff, previous_attempts: Sequence[Attempt] = ()
    ) -> RemediationResult:
        """A fix already denied, timed out or executed this run is not proposed again; one
        that failed on the target may be."""
        if handoff.run_id != self.tools.run_id:
            raise ValueError("Responder tools must belong to the investigation run")
        if (
            handoff.status != "resolved"
            or handoff.recipient != "remediator"
            or not handoff.root_causes
            or handoff.unresolved_questions
            or handoff.confidence not in {"medium", "high"}
            or handoff.stop_reason != "completed"
            or any(
                not set(c.evidence_ids) <= set(handoff.evidence_ids) for c in handoff.root_causes
            )
        ):
            return RemediationResult(
                run_id=handoff.run_id,
                status="inconclusive",
                proposals=(),
                reasoning="A completed, cited investigation is required before proposing fixes.",
                prior_loop_id=handoff.loop_id,
                loop_id=None,
                stop_reason=None,
            )
        journal = _Journal(self.recorder)
        ruled_out = {a["command"]: a for a in previous_attempts if a["outcome"] != "failed"}
        session = ProposalSession(self.tools, handoff, ruled_out)
        result = await AgentLoop(self.client, journal, clock=self.clock).run(
            AgentConfig(
                run_id=handoff.run_id,
                agent="remediator",
                system_prompt=PROMPT,
                run_context={
                    "investigation": handoff.model_dump(mode="json"),
                    "remedies": [
                        {
                            "command": r.command.name,
                            "risk": r.command.risk.value,
                            "services": r.services,
                            "indication": r.indication,
                        }
                        for r in REMEDIES
                    ],
                    **({"previous_attempts": list(previous_attempts)} if previous_attempts else {}),
                },
                tools=(*evidence_tools(self.tools), session.tool()),
                model=self.model,
                token_budget=self.token_budget,
                max_tool_calls=self.max_tool_calls,
            )
        )
        status: Literal["pending_approval", "executed", "escalated", "inconclusive"] = "escalated"
        reasoning = f"Remediation loop stopped: {result.stop_reason}; reconcile proposal outcomes."
        if result.stop_reason == "completed":
            try:
                reasoning = RemediationSummary.model_validate_json(result.message).reasoning
                if (
                    session.proposals
                    and all(
                        p.outcome == "submitted"
                        and p.gate_status
                        in {
                            ActionStatus.pending,
                            ActionStatus.executed,
                        }
                        for p in session.proposals
                    )
                    and {p.cause_index for p in session.proposals} | session.shared.keys()
                    == set(range(len(handoff.root_causes)))
                ):
                    status = (
                        "pending_approval"
                        if any(p.gate_status is ActionStatus.pending for p in session.proposals)
                        else "executed"
                    )
            except ValueError:
                reasoning = "Invalid model summary; retained actual proposal outcomes for review."
        payload = RemediationResult(
            run_id=handoff.run_id,
            status=status,
            proposals=tuple(session.proposals),
            reasoning=reasoning,
            prior_loop_id=handoff.loop_id,
            loop_id=result.loop_id,
            stop_reason=result.stop_reason,
        )
        await journal.record(
            StepState(
                handoff.run_id,
                "remediator",
                result.loop_id,
                journal.sequence + 1,
                "result",
                payload.model_dump_json(),
                summary=payload.status,
            )
        )
        return payload
