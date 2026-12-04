"""Explicit evidence-read bindings for the reusable agent loop."""

from functools import partial
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from app.bus.events import LogLevel, MetricName, Service
from app.llm.agent_loop import AgentTool
from app.responders.tools import ResponderTools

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


def evidence_tools(tools: ResponderTools) -> tuple[AgentTool, ...]:
    """Bind only public evidence reads to the caller's already-scoped run."""
    return (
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
