"""Single-agent baseline for investigating a simulated incident."""

import json
from collections.abc import Sequence
from math import isfinite
from pathlib import Path
from typing import Any, Literal, get_args

from pydantic import BaseModel, ConfigDict

from app.bus.events import MetricName, Service
from app.db.models import ActionStatus
from app.llm.client import CallMetadata, LLMClient, LLMError
from app.responders.contracts import ResponderLimits, ResponderResult, ResponderTools
from app.scenarios.spec import EXPECTED_FIXES


class Choice(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SearchLogs(Choice):
    kind: Literal["search_logs"]
    query: str
    service: Service | None


class ReadMetrics(Choice):
    kind: Literal["read_metrics"]
    name: MetricName | None
    service: Service | None


class ListDeploys(Choice):
    kind: Literal["list_deploys"]
    service: Service | None


class ReadConfig(Choice):
    kind: Literal["read_config"]
    service: Service


class ProposeFix(Choice):
    kind: Literal["propose_fix"]
    command: str
    reasoning: str
    cited_event_ids: list[int]


class Finish(Choice):
    kind: Literal["finish"]
    diagnosis: str


class ResponderDecision(Choice):
    action: SearchLogs | ReadMetrics | ListDeploys | ReadConfig | ProposeFix | Finish


type ReadChoice = SearchLogs | ReadMetrics | ListDeploys | ReadConfig

FIXES = frozenset(EXPECTED_FIXES.values())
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
    ) -> None:
        limits = limits or ResponderLimits()
        if limits.max_tool_calls < 0 or limits.evidence_rows_per_read <= 0:
            raise ValueError("Invalid responder limits")
        self.llm = llm
        self.model = model
        self.max_output_tokens = max_output_tokens
        self.limits = limits

    @property
    def max_tool_calls(self) -> int:
        return self.limits.max_tool_calls

    async def respond(self, incident: str, tools: ResponderTools) -> ResponderResult:
        instructions = PROMPT.read_text(encoding="utf-8")
        history: list[dict[str, Any]] = []
        visible_evidence: set[int] = set()
        proposed_fixes: set[str] = set()
        calls: list[CallMetadata] = []
        tool_calls = 0
        for _ in range(self.limits.max_tool_calls + 1):
            try:
                result = await self.llm.generate_structured(
                    json.dumps(
                        {
                            "incident": incident[:4000],
                            "approved_remediations": sorted(FIXES),
                            "remaining_tool_calls": self.limits.max_tool_calls - tool_calls,
                            "history": history,
                        }
                    ),
                    ResponderDecision,
                    model=self.model,
                    max_output_tokens=self.max_output_tokens,
                    instructions=instructions,
                )
            except LLMError as error:
                calls.append(error.metadata)
                return ResponderResult(None, tool_calls, tuple(calls), "failed", "llm_error")
            calls.append(result.metadata)
            action = result.output.action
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
                try:
                    status = await tools.propose_fix(
                        action.command,
                        reasoning=reasoning[:1000],
                        cited_event_ids=ids,
                    )
                except Exception:
                    return ResponderResult(None, tool_calls, tuple(calls), "failed", "tool_error")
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
                tool_calls += 1
                try:
                    rows = await self._read(action, tools)
                    evidence = self._evidence(action, rows, visible_evidence)
                except Exception:
                    return ResponderResult(None, tool_calls, tuple(calls), "failed", "tool_error")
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
                    action.query[:200], service=action.service, limit=limit
                )
            case ReadMetrics():
                return await tools.read_metrics(action.name, service=action.service, limit=limit)
            case ListDeploys():
                return await tools.list_deploys(service=action.service, limit=limit)
            case ReadConfig():
                row = await tools.read_config(action.service)
                return [row] if row is not None else []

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
        if data.get("name") in ("checkout_error_rate", "checkout_p95_latency_ms") and (
            type(value) is int or (type(value) is float and isfinite(value))
        ):
            projected["name"] = data["name"]
            projected["value"] = value
    else:
        context = data.get("context")
        if isinstance(context, dict):
            version = context.get("version")
            if isinstance(action, ListDeploys) and isinstance(version, str) and version.strip():
                projected["version"] = version.strip()[:200]
            if isinstance(action, ReadConfig) and isinstance(values := context.get("values"), dict):
                settings = {
                    key: values[key]
                    for key in ("pool_size", "timeout_ms", "fallback_enabled", "fallback")
                    if type(value := values.get(key)) in (bool, int)
                    or (type(value) is float and isfinite(value))
                }
                if settings:
                    projected["config"] = settings
    return projected
