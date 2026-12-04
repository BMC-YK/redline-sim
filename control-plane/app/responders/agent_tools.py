"""Explicit evidence-read bindings for the reusable agent loop."""

from functools import partial
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field

from app.bus.events import LogLevel, MetricName, Service
from app.commands.remediations import REMEDIES
from app.llm.agent_loop import AgentTool
from app.responders.tools import ResponderTools
from app.scenarios.spec import EXPECTED_FIXES

# Every row goes back into the prompt, so keep reads small (NFR-03: about $0.10 per run).
EvidenceLimit = Annotated[int, Field(strict=True, ge=1, le=20)]


class DeployArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    service: Service | None = None
    limit: EvidenceLimit = 10


class LogArguments(DeployArguments):
    query: str = ""
    level: LogLevel | None = None


class MetricArguments(DeployArguments):
    name: MetricName | None = None


class OverviewArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    service: Service | None = None


# What each approved fix is for: operator knowledge, not the answer key. The single agent and
# the Remediator always had it; the Investigator uses it as failure types to test.
FIX_CATALOG = sorted(
    (
        {"command": r.command.name, "fixes": r.indication}
        for r in REMEDIES
        if r.command.name in frozenset(EXPECTED_FIXES.values())
    ),
    key=lambda item: item["command"],
)


def evidence_rows(output: Any) -> list[Any]:
    """The telemetry rows a read returned: a list, or a service overview's ``events``."""
    if isinstance(output, list):
        return output
    if isinstance(output, dict) and isinstance(output.get("events"), list):
        return list(output["events"])
    return []


def evidence_tools(tools: ResponderTools) -> tuple[AgentTool, ...]:
    """Bind only public evidence reads to the caller's already-scoped run."""
    return (
        AgentTool.from_sync(
            "service_overview",
            "Every service at a glance (or one, with service): each metric's first, min, max "
            "and latest value against its alert threshold, sharp drops (restarts), log counts "
            "by level and the most repeated errors and warnings. The events behind them come "
            "with evidence IDs. One read; start here.",
            OverviewArguments,
            tools.service_overview,
        ),
        AgentTool.from_sync(
            "search_logs",
            "Search this run's log lines, newest first, with evidence IDs. A line matches if it "
            "contains ANY word of query (case-insensitive); an empty query returns the newest "
            "lines. Narrow with service and level (level=error finds failures fast).",
            LogArguments,
            partial(tools.search_logs, match="any"),
        ),
        AgentTool.from_sync(
            "read_metrics",
            "Read saved metrics with evidence IDs",
            MetricArguments,
            tools.read_metrics,
        ),
        AgentTool.from_sync(
            "list_deploys", "Read saved deployments", DeployArguments, tools.list_deploys
        ),
    )
