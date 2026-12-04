"""Single-agent baseline for investigating a simulated incident."""

import json
import logging
from collections.abc import Sequence
from math import isfinite
from pathlib import Path
from typing import Any, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field

from app.bus.events import LogLevel, MetricName, Service
from app.commands.remediations import REMEDIES
from app.db.models import ActionStatus
from app.llm.agent_loop import StepRecorder
from app.llm.client import CallMetadata, LLMClient, LLMError
from app.llm.step_recorder import DatabaseStepRecorder
from app.responders.contracts import ResponderLimits, ResponderResult, ResponderTools
from app.responders.journal import StepJournal
from app.scenarios.spec import EXPECTED_FIXES


class Choice(BaseModel):
    model_config = ConfigDict(extra="forbid")


# Shown in the Live Console feed as the agent's own words, so they stay short.
REASON = "One short first-person sentence (12 words max): what you're checking and why."


class SearchLogs(Choice):
    kind: Literal["search_logs"]
    reason: str = Field(description=REASON)
    query: str = Field(description="Words to look for; a line matches if it has any of them.")
    service: Service | None
    level: LogLevel | None = Field(description='"error" shows failures; null for every level.')


class ReadMetrics(Choice):
    kind: Literal["read_metrics"]
    reason: str = Field(description=REASON)
    name: MetricName | None
    service: Service | None


class ListDeploys(Choice):
    kind: Literal["list_deploys"]
    reason: str = Field(description=REASON)
    service: Service | None


class ProposeFix(Choice):
    kind: Literal["propose_fix"]
    command: str
    reasoning: str = Field(description="Two short sentences max: the evidence and why this fix.")
    cited_event_ids: list[int]


class Finish(Choice):
    kind: Literal["finish"]
    diagnosis: str = Field(description="Two short sentences max: the most likely cause.")


class ResponderDecision(Choice):
    action: SearchLogs | ReadMetrics | ListDeploys | ProposeFix | Finish


type ReadChoice = SearchLogs | ReadMetrics | ListDeploys

FIXES = frozenset(EXPECTED_FIXES.values())
# What each fix is for, so the agent can act once evidence matches one (operator knowledge,
# the same the Remediator gets; not the answer key).
REMEDIATION_MENU = sorted(
    (
        {"command": r.command.name, "fixes": r.indication}
        for r in REMEDIES
        if r.command.name in FIXES
    ),
    key=lambda item: item["command"],
)
# Refused repeats and invalid proposals use a model step but no tool call; these spare steps
# keep a few of them from ending the run before the tool budget is spent.
SPARE_STEPS = 4
log = logging.getLogger(__name__)
PROPOSAL_STATUSES = frozenset(status.value for status in ActionStatus)
PROMPT = Path(__file__).with_name("prompts") / "single_agent.md"


class SingleAgentResponder:
    def __init__(
        self,
        llm: LLMClient,
        *,
        model: str,
        max_output_tokens: int,
        limits: ResponderLimits | None = None,
        recorder: StepRecorder | None = None,
    ) -> None:
        limits = limits or ResponderLimits()
        if (
            limits.max_tool_calls < 0
            or limits.evidence_rows_per_read <= 0
            or limits.token_budget <= 0
        ):
            raise ValueError("Invalid responder limits")
        self.llm = llm
        self.model = model
        self.max_output_tokens = max_output_tokens
        self.limits = limits
        self.recorder = recorder or DatabaseStepRecorder()

    @property
    def max_tool_calls(self) -> int:
        return self.limits.max_tool_calls

    async def respond(self, incident: str, tools: ResponderTools) -> ResponderResult:
        instructions = PROMPT.read_text(encoding="utf-8")
        history: list[dict[str, Any]] = []
        visible_evidence: set[int] = set()
        proposed_fixes: set[str] = set()
        reads_done: set[str] = set()
        calls: list[CallMetadata] = []
        tool_calls = 0
        tokens = 0
        journal = StepJournal(self.recorder, tools, "single_agent")
        for _ in range(self.limits.max_tool_calls + 1 + SPARE_STEPS):
            remaining_tokens = self.limits.token_budget - tokens
            if remaining_tokens <= 0:
                return ResponderResult(
                    None, tool_calls, tuple(calls), "budget_exhausted", "token_budget"
                )
            try:
                result = await self.llm.generate_structured(
                    json.dumps(
                        {
                            "incident": incident[:4000],
                            "approved_remediations": REMEDIATION_MENU,
                            "remaining_tool_calls": self.limits.max_tool_calls - tool_calls,
                            "history": history,
                        }
                    ),
                    ResponderDecision,
                    model=self.model,
                    max_output_tokens=min(self.max_output_tokens, remaining_tokens),
                    instructions=instructions,
                )
            except LLMError as error:
                calls.append(error.metadata)
                await journal.record("model_returned", "model", error.kind, error.metadata)
                return ResponderResult(None, tool_calls, tuple(calls), "failed", "llm_error")
            calls.append(result.metadata)
            tokens += _tokens(result.metadata)
            action = result.output.action
            await journal.record("model_returned", "model", _rationale(action), result.metadata)
            if isinstance(action, Finish):
                diagnosis = action.diagnosis.strip()
                if diagnosis:
                    return ResponderResult(diagnosis[:1000], tool_calls, tuple(calls), "finished")
                history.append(
                    {"error": "Provide a nonempty diagnosis or explain insufficient evidence."}
                )
                continue
            if tool_calls == self.limits.max_tool_calls:
                return ResponderResult(
                    None, tool_calls, tuple(calls), "budget_exhausted", "tool_call_limit"
                )

            if isinstance(action, ProposeFix):
                ids = list(dict.fromkeys(action.cited_event_ids))
                reasoning = action.reasoning.strip()
                if (
                    action.command not in FIXES
                    or not reasoning
                    or not ids
                    or not visible_evidence.issuperset(ids)
                ):
                    history.append(
                        {"error": "Use an approved remediation and cite observed evidence."}
                    )
                    continue
                if action.command in proposed_fixes:
                    history.append({"error": "This remediation was already proposed in this run."})
                    continue
                proposed_fixes.add(action.command)
                tool_calls += 1
                await journal.record("tool_requested", action.kind, action.command)
                try:
                    status = await tools.propose_fix(
                        action.command,
                        reasoning=reasoning[:1000],
                        cited_event_ids=ids,
                    )
                except Exception:
                    log.exception("Single agent %s failed", action.kind)
                    await journal.record("tool_returned", action.kind, "error")
                    return ResponderResult(None, tool_calls, tuple(calls), "failed", "tool_error")
                await journal.record("tool_returned", action.kind, str(status))
                history.append(
                    {
                        "action": action.kind,
                        "command": action.command,
                        "status": (
                            status
                            if isinstance(status, str) and status in PROPOSAL_STATUSES
                            else "unknown"
                        ),
                    }
                )
            else:
                signature = _read_signature(action)
                if signature in reads_done:
                    # Same read, same answer: say so without spending a tool call on it.
                    history.append(
                        {
                            "error": "You already made this exact read; its result is above. "
                            "Read something else or propose a fix."
                        }
                    )
                    continue
                reads_done.add(signature)
                tool_calls += 1
                await journal.record("tool_requested", action.kind, _describe(action))
                try:
                    rows = await self._read(action, tools)
                    evidence = self._evidence(action, rows, visible_evidence)
                except Exception:
                    log.exception("Single agent %s failed", action.kind)
                    await journal.record("tool_returned", action.kind, "error")
                    return ResponderResult(None, tool_calls, tuple(calls), "failed", "tool_error")
                await journal.record("tool_returned", action.kind, f"{len(evidence)} events")
                history.append(
                    {
                        "action": action.kind,
                        "evidence": evidence,
                    }
                )

        return ResponderResult(
            None, tool_calls, tuple(calls), "budget_exhausted", "model_step_limit"
        )

    async def _read(self, action: ReadChoice, tools: ResponderTools) -> Sequence[dict[str, Any]]:
        limit = self.limits.evidence_rows_per_read
        match action:
            case SearchLogs():
                return await tools.search_logs(
                    action.query[:200],
                    service=action.service,
                    limit=limit,
                    level=action.level,
                    match="any",
                )
            case ReadMetrics():
                return await tools.read_metrics(action.name, service=action.service, limit=limit)
            case ListDeploys():
                return await tools.list_deploys(service=action.service, limit=limit)

    def _evidence(
        self, action: ReadChoice, rows: Sequence[dict[str, Any]], visible: set[int]
    ) -> list[dict[str, Any]]:
        evidence = []
        for row in rows[: self.limits.evidence_rows_per_read]:
            ident = row.get("id")
            if isinstance(ident, int) and not isinstance(ident, bool) and ident > 0:
                projection = project_evidence(action, row)
                if not projection.keys() - {"service", "recorded_at"}:
                    continue
                visible.add(ident)
                evidence.append({"id": ident, **projection})
        return evidence


def project_evidence(action: ReadChoice, row: dict[str, Any]) -> dict[str, Any]:
    data = row.get("data", row)
    if not isinstance(data, dict):
        return {}
    projected: dict[str, Any] = {}
    if row.get("service") in get_args(Service):
        projected["service"] = row["service"]
    if isinstance(recorded_at := row.get("recorded_at"), str):
        projected["recorded_at"] = recorded_at[:64]
    if isinstance(action, SearchLogs):
        message = data.get("message")
        if isinstance(message, str) and message.strip():
            projected["message"] = message[:1000]
            if data.get("level") in ("debug", "info", "warning", "error"):
                projected["level"] = data["level"]
    elif isinstance(action, ReadMetrics):
        value = data.get("value")
        if data.get("name") in ("checkout_error_rate", "checkout_p95_latency_ms", "memory_mb") and (
            type(value) is int or (type(value) is float and isfinite(value))
        ):
            projected["name"] = data["name"]
            projected["value"] = value
    else:  # ListDeploys
        context = data.get("context")
        version = context.get("version") if isinstance(context, dict) else None
        message = data.get("message")
        if isinstance(version, str) and version.strip():
            projected["version"] = version.strip()[:200]
        elif isinstance(message, str) and message.startswith("deploy: "):
            # The target's own deploy lines: "deploy: <service> version <version>".
            projected["message"] = message[:200]
    return projected


def _tokens(metadata: CallMetadata) -> int:
    counts = (metadata.input_tokens, metadata.output_tokens)
    return sum(n for n in counts if type(n) is int and n >= 0)


def _rationale(action: ReadChoice | ProposeFix | Finish) -> str:
    """One line for the Live Console feed: the agent's own words where it gave any."""
    match action:
        case ProposeFix():
            text = action.reasoning
        case Finish():
            text = action.diagnosis
        case _:
            text = action.reason
    return text.strip().splitlines()[0][:200] if text.strip() else f"calls {action.kind}"


def _read_signature(action: ReadChoice) -> str:
    """What a read asks for, ignoring its stated reason and the query's case and spacing."""
    fields = action.model_dump(exclude={"reason"})
    if isinstance(action, SearchLogs):
        fields["query"] = " ".join(action.query.lower().split())
    return json.dumps(fields, sort_keys=True)


def _describe(action: ReadChoice) -> str:
    match action:
        case SearchLogs():
            level = f" level={action.level}" if action.level else ""
            return f"query={action.query[:100]!r} service={action.service}{level}"
        case ReadMetrics():
            return f"name={action.name} service={action.service}"
        case ListDeploys():
            return f"service={action.service}"
