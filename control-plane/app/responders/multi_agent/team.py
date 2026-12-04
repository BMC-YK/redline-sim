"""The multi-agent responder (FR-06, FR-07): First Responder → Investigator → Remediator.

One ``ResponderStrategy`` the Runner can pick, like the runbook and the single agent. The
First Responder triages once. Then each cycle the Investigator diagnoses, the Remediator
proposes a fix, and the team waits for the decision (a trainee has 20 s in training; it is
immediate in benchmark mode). If the fix is denied, times out, or runs while the system
stays unhealthy, the next cycle starts at the Investigator with that feedback (FR-30,
docs/Example Data Flow.md steps 7-9). The team stops when the system has recovered, when
nothing new can be tried, or after ``MAX_CYCLES``. The Runner's 5-minute limit still applies.

Budget per cycle: 10 tool calls (2 triage, first cycle only; 5 investigation;
3 remediation) and ``token_budget`` tokens split the same way.

Triage reads the run's saved alerts itself, so ``incident`` is only context. The team needs
the run's ``AsyncResponderTools`` (the roles use its sync tools).
"""

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from pydantic import BaseModel

from app.config import APPROVAL_TIMEOUT_SECONDS
from app.llm.agent_loop import StepRecorder, StepState, StopReason
from app.llm.client import CallMetadata, LLMClient, LLMError, LLMResult
from app.llm.step_recorder import DatabaseStepRecorder
from app.responders.alerts import AlertSource, DatabaseAlertSource
from app.responders.budgets import MAX_CYCLES, TOOL_CALLS, team_tool_calls_cap
from app.responders.contracts import ResponderResult, ResponderTools
from app.responders.handoff import Attempt, EarlierLook
from app.responders.multi_agent.first_responder import FirstResponder
from app.responders.multi_agent.investigator import Investigator
from app.responders.multi_agent.remediator import Remediator
from app.responders.remediation_tools import ProposalResult
from app.responders.tools import AsyncResponderTools
from app.responders.tools import ResponderTools as RunTools

# Per cycle, split 2/5/3 like the tool calls. Every call re-sends the conversation, so an
# Investigator's 4th call alone is ~7k input; 30k per cycle (15k for it) cut runs short.
# Three full cycles stay within NFR-03's $0.10 average at gpt-5.6-luna's rates.
TOKEN_BUDGET = 100_000
DECISION_WAIT_S = APPROVAL_TIMEOUT_SECONDS + 5  # the Gate auto-denies after 20 s
DECISION_POLL_S = 1.0
_NO_RETRY = frozenset({"llm_error", "timeout", "usage_unavailable"})


class TeamResponder:
    def __init__(
        self,
        client: LLMClient,
        *,
        model: str,
        recovered: Callable[[int], bool],
        token_budget: int = TOKEN_BUDGET,
        recorder: StepRecorder | None = None,
        alerts: AlertSource | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        decision_wait_s: float = DECISION_WAIT_S,
    ) -> None:
        """``recovered(run_id)``: is the system healthy again (the health probe's check)."""
        self.client = client
        self.model = model
        self.recovered = recovered
        self.token_budget = token_budget
        self.recorder = recorder or DatabaseStepRecorder()
        self.alerts = alerts or DatabaseAlertSource()
        self.clock = clock
        self.sleep = sleep
        self.decision_wait_s = decision_wait_s

    @property
    def max_tool_calls(self) -> int:
        return team_tool_calls_cap()

    async def respond(self, incident: str, tools: ResponderTools) -> ResponderResult:
        if not isinstance(tools, AsyncResponderTools):
            raise TypeError("The multi-agent team needs the run's AsyncResponderTools")
        run_tools = tools.tools
        client = _MeteredClient(self.client)
        recorder = _CountingRecorder(self.recorder)
        stops: list[StopReason | None] = []

        def options(role: str) -> dict[str, Any]:
            share = self.token_budget * TOOL_CALLS[role] // sum(TOOL_CALLS.values())
            return {
                "model": self.model,
                "token_budget": max(1, share),
                "clock": self.clock,
                "max_tool_calls": TOOL_CALLS[role],
            }

        def result(diagnosis: str | None, *, exhausted: bool = False) -> ResponderResult:
            return _result(
                diagnosis, recorder.tool_calls, tuple(client.calls), stops, exhausted=exhausted
            )

        diagnosis: str | None = None
        try:
            triage = await FirstResponder(
                client, recorder, self.alerts, run_tools, **options("first_responder")
            ).run(run_tools.run_id)
            stops.append(triage.stop_reason)
            if triage.recipient is None:  # no alerts, or the run already ended
                return result(None)
            attempts: list[Attempt] = []
            looks: list[EarlierLook] = []
            for cycle in range(MAX_CYCLES):
                investigator = Investigator(client, recorder, run_tools, **options("investigator"))
                investigation = await investigator.run(triage, attempts, looks)
                stops.append(investigation.stop_reason)
                if investigation.recipient is None:
                    # No supported cause yet: look again, starting from what was read and what
                    # is still open, like a failed fix sends the team back. A broken model call
                    # or the time limit ends it; so does the last cycle.
                    if cycle == MAX_CYCLES - 1 or investigation.stop_reason in _NO_RETRY:
                        return result(diagnosis)
                    looks.append(
                        {
                            "reasoning": investigation.reasoning,
                            "open_questions": list(investigation.unresolved_questions),
                            "evidence": [
                                event.model_dump(mode="json")
                                for event in investigator.evidence_read
                            ],
                        }
                    )
                    continue
                diagnosis = " ".join(c.description for c in investigation.root_causes)[:1000]
                remediation = await Remediator(
                    client, recorder, run_tools, **options("remediator")
                ).run(investigation, attempts)
                stops.append(remediation.stop_reason)
                submitted = [
                    p
                    for p in remediation.proposals
                    if p.outcome == "submitted" and p.action_id is not None
                ]
                if not submitted:  # nothing new the catalog allows
                    return result(diagnosis)
                outcomes = await self._outcomes(run_tools, submitted)
                if any(a["outcome"] == "executed" for a in outcomes) and await asyncio.to_thread(
                    self.recovered, run_tools.run_id
                ):
                    return result(diagnosis)
                if any(a["outcome"] == "cancelled" for a in outcomes):  # the run was stopped
                    return result(diagnosis)
                attempts.extend(outcomes)
            return result(diagnosis, exhausted=True)
        except Exception:
            return ResponderResult(
                diagnosis, recorder.tool_calls, tuple(client.calls), "failed", "tool_error"
            )

    async def _outcomes(
        self, tools: RunTools, proposals: Sequence[ProposalResult]
    ) -> list[Attempt]:
        """Wait for each proposal's decision; what happened becomes the next cycle's feedback."""
        attempts: list[Attempt] = []
        for proposal in proposals:
            assert proposal.action_id is not None
            waited = 0.0
            while True:
                state = await asyncio.to_thread(tools.proposal_outcome, proposal.action_id)
                if state["status"] != "pending" or waited >= self.decision_wait_s:
                    break
                await self.sleep(DECISION_POLL_S)
                waited += DECISION_POLL_S
            attempts.append(_attempt(proposal.command, state))
        return attempts


def _attempt(command: str, state: dict[str, Any]) -> Attempt:
    match state["status"]:
        case "executed":
            return {"command": command, "outcome": "executed"}
        case "failed":
            return {"command": command, "outcome": "failed"}
        case "cancelled":
            return {"command": command, "outcome": "cancelled"}
        case "denied" if state["verdict"] != "timeout":
            return {"command": command, "outcome": "denied", "reason": state["reason"]}
        case _:  # timed out, or still undecided after the Gate's timeout
            return {"command": command, "outcome": "timed_out"}


def _result(
    diagnosis: str | None,
    tool_calls: int,
    calls: tuple[CallMetadata, ...],
    stops: list[StopReason | None],
    *,
    exhausted: bool,
) -> ResponderResult:
    if "llm_error" in stops:
        return ResponderResult(diagnosis, tool_calls, calls, "failed", "llm_error")
    if "tool_limit" in stops:
        return ResponderResult(diagnosis, tool_calls, calls, "budget_exhausted", "tool_call_limit")
    if exhausted or {"token_budget", "timeout", "usage_unavailable"} & set(stops):
        return ResponderResult(diagnosis, tool_calls, calls, "budget_exhausted")
    return ResponderResult(diagnosis, tool_calls, calls, "finished")


class _MeteredClient:
    """Keeps every call's usage, for the run's token and cost totals (US-08)."""

    def __init__(self, client: LLMClient) -> None:
        self.client = client
        self.calls: list[CallMetadata] = []

    async def generate_text(
        self, prompt: str, *, model: str, max_output_tokens: int, instructions: str | None = None
    ) -> LLMResult[str]:
        try:
            result = await self.client.generate_text(
                prompt, model=model, max_output_tokens=max_output_tokens, instructions=instructions
            )
        except LLMError as error:
            self.calls.append(error.metadata)
            raise
        self.calls.append(result.metadata)
        return result

    async def generate_structured[T: BaseModel](
        self,
        prompt: str,
        schema: type[T],
        *,
        model: str,
        max_output_tokens: int,
        instructions: str | None = None,
    ) -> LLMResult[T]:
        try:
            result = await self.client.generate_structured(
                prompt,
                schema,
                model=model,
                max_output_tokens=max_output_tokens,
                instructions=instructions,
            )
        except LLMError as error:
            self.calls.append(error.metadata)
            raise
        self.calls.append(result.metadata)
        return result


class _CountingRecorder:
    """Journals every step and counts the tool calls the roles made."""

    def __init__(self, recorder: StepRecorder) -> None:
        self.recorder = recorder
        self.tool_calls = 0

    async def record(self, step: StepState) -> None:
        await self.recorder.record(step)
        if step.phase == "tool_requested":
            self.tool_calls += 1
