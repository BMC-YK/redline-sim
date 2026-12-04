"""Tool and budget contracts shared by responder strategies."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from app.bus.events import LogLevel, MetricName, Service
from app.llm.client import CallMetadata


class ResponderTools(Protocol):
    """Run-scoped tools. Implementations must remove secrets from free-text fields."""

    async def search_logs(
        self,
        query: str,
        *,
        service: Service | None,
        limit: int,
        level: LogLevel | None = None,
        match: Literal["phrase", "any"] = "phrase",
    ) -> Sequence[dict[str, Any]]:
        """Log lines, newest first. "phrase" (the runbook) needs the whole query in the line;
        "any" (AI agents) matches a line containing any of its words."""
        ...

    async def read_metrics(
        self, name: MetricName | None, *, service: Service | None, limit: int
    ) -> Sequence[dict[str, Any]]: ...

    async def list_deploys(
        self, *, service: Service | None, limit: int
    ) -> Sequence[dict[str, Any]]: ...

    async def propose_fix(
        self, name: str, *, reasoning: str, cited_event_ids: Sequence[int]
    ) -> str:
        """Submit through the Approval Gate and return its status."""
        ...


@dataclass(frozen=True)
class ResponderLimits:
    max_tool_calls: int = 10
    evidence_rows_per_read: int = 10
    # Reported input + output tokens for the whole run (FR-09). Each call re-sends the history,
    # so a hard scenario's 10 reads can pass 30k; 60k is about $0.012 at gpt-5.6-luna's rates.
    token_budget: int = 60_000


@dataclass(frozen=True)
class ResponderResult:
    diagnosis: str | None
    tool_calls: int
    calls: tuple[CallMetadata, ...]
    status: Literal["finished", "budget_exhausted", "failed"]
    reason: (
        Literal["tool_call_limit", "model_step_limit", "token_budget", "llm_error", "tool_error"]
        | None
    ) = None
