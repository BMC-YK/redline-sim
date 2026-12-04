import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.llm.agent_loop import StepState
from app.llm.fake_client import FakeLLMClient
from app.responders.base import ResponderStrategy
from app.responders.contracts import ResponderLimits, ResponderResult
from app.responders.runbook import NO_MATCH, NO_MATCH_SUMMARY, RunbookResponder
from app.responders.single_agent import SingleAgentResponder
from app.responders.tools import AsyncResponderTools

START = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


class FakeTools:
    """Logs as the run's telemetry; search_logs works like ResponderTools.search_logs."""

    def __init__(self) -> None:
        self.logs: list[dict[str, Any]] = []
        self.statuses: list[str] = []  # what each proposal returns, in order
        self.proposals: list[tuple[str, list[int]]] = []
        self.searches = 0

    def log(self, service: str, level: str, message: str, seconds: float = 0) -> int:
        row_id = len(self.logs) + 1
        self.logs.append(
            {
                "id": row_id,
                "service": service,
                "recorded_at": (START + timedelta(seconds=seconds)).isoformat(),
                "data": {"kind": "log", "level": level, "message": message},
            }
        )
        return row_id

    async def search_logs(
        self,
        query: str,
        *,
        service: str | None,
        limit: int,
        level: str | None = None,
        match: str = "phrase",
    ) -> Sequence[dict[str, Any]]:
        assert match == "phrase"  # the runbook's clues are exact phrases
        self.searches += 1
        found = [
            row
            for row in reversed(self.logs)  # newest first
            if query.lower() in row["data"]["message"].lower()
            and (service is None or row["service"] == service)
        ]
        return found[:limit]

    async def read_metrics(self, *args: Any, **kwargs: Any) -> Sequence[dict[str, Any]]:
        raise AssertionError("the runbook reads logs only")

    async def list_deploys(self, *args: Any, **kwargs: Any) -> Sequence[dict[str, Any]]:
        raise AssertionError("the runbook reads logs only")

    async def propose_fix(
        self, name: str, *, reasoning: str, cited_event_ids: Sequence[int]
    ) -> str:
        self.proposals.append((name, list(cited_event_ids)))
        return self.statuses.pop(0) if self.statuses else "pending"


def run(tools: FakeTools, limits: ResponderLimits | None = None) -> ResponderResult:
    return asyncio.run(RunbookResponder(limits).respond("checkout_error_rate high", tools))


@pytest.mark.parametrize(
    ("service", "level", "message", "fix"),
    [
        ("orders", "error", "QueuePool limit reached: size 1", "revert_orders_db_config"),
        (
            "orders",
            "error",
            "timeout calling inventory /reserve after 5.0s for order 12",
            "enable_orders_timeout_fallback",
        ),
        (
            "inventory",
            "warning",
            "slow response on POST /reserve: 2400 ms",
            "enable_orders_timeout_fallback",
        ),
        ("inventory", "warning", "memory usage high: 214 MB of 256 MB", "disable_leak_and_restart"),
    ],
)
def test_each_fault_log_gets_its_fix(service: str, level: str, message: str, fix: str) -> None:
    tools = FakeTools()
    evidence = tools.log(service, level, message)
    result = run(tools)
    assert tools.proposals == [(fix, [evidence])]
    assert (result.status, result.calls) == ("finished", ())
    assert result.diagnosis is not None


def test_a_storefront_error_right_after_its_deploy_is_rolled_back() -> None:
    tools = FakeTools()
    deploy = tools.log("storefront", "info", "deploy: storefront version broken")
    error = tools.log("storefront", "error", "error calling orders /orders: ConnectError", 8)
    result = run(tools)
    assert tools.proposals == [("rollback_deployment", [deploy, error])]
    assert result.diagnosis == "A storefront deploy broke its calls to orders."


@pytest.mark.parametrize("deploy_at", [None, -61.0])
def test_no_rollback_without_a_recent_deploy(deploy_at: float | None) -> None:
    tools = FakeTools()
    if deploy_at is not None:
        tools.log("storefront", "info", "deploy: storefront version v2", deploy_at)
    tools.log("storefront", "error", "error calling orders /orders: ConnectError")
    result = run(tools)
    assert tools.proposals == []
    assert (result.diagnosis, result.status) == (None, "finished")


def test_f5_has_no_rule_on_purpose() -> None:
    tools = FakeTools()
    tools.log("storefront", "warning", "redis unavailable reading product cache")
    assert run(tools).diagnosis is None
    assert tools.proposals == []


def test_decoys_do_not_set_off_rules() -> None:
    tools = FakeTools()
    tools.log("orders", "warning", "QueuePool limit reached")  # D1 text, but only a warning
    tools.log("storefront", "warning", "slow response on GET /catalog: 900 ms")  # D3
    assert run(tools).diagnosis is None
    assert tools.proposals == []


def test_an_error_rule_wins_over_a_decoy_warning() -> None:
    tools = FakeTools()
    tools.log("inventory", "warning", "memory usage high: 230 MB of 256 MB")  # D1 decoy
    evidence = tools.log("orders", "error", "QueuePool limit reached: size 1")
    run(tools)
    assert tools.proposals == [("revert_orders_db_config", [evidence])]


def test_a_failed_fix_is_retried_once_and_a_denied_one_never() -> None:
    tools = FakeTools()
    tools.log("orders", "error", "QueuePool limit reached")
    tools.statuses = ["failed", "denied"]
    assert run(tools).status == "finished"
    assert [name for name, _ in tools.proposals] == ["revert_orders_db_config"] * 2

    tools.proposals, tools.statuses = [], ["failed", "failed"]
    result = run(tools)
    assert len(tools.proposals) == 2
    assert (result.status, result.reason) == ("failed", "tool_error")
    assert result.diagnosis is not None  # the diagnosis stands; sending the fix failed


def test_the_tool_call_budget_is_enforced() -> None:
    tools = FakeTools()
    tools.log("inventory", "warning", "memory usage high")  # the last rule checked
    result = run(tools, ResponderLimits(max_tool_calls=2))
    assert (result.status, result.reason, result.tool_calls) == (
        "budget_exhausted",
        "tool_call_limit",
        2,
    )
    assert tools.searches == 2 and tools.proposals == []


def test_the_same_logs_give_the_same_result() -> None:
    tools = FakeTools()
    tools.log("inventory", "warning", "memory usage high")
    tools.log("orders", "error", "timeout calling inventory /reserve after 5.0s")
    first, second = run(tools), run(tools)
    assert first == second
    assert tools.proposals[0] == tools.proposals[1]


def test_every_responder_implements_the_shared_interface() -> None:
    strategies: list[ResponderStrategy] = [  # mypy checks the signatures
        RunbookResponder(),
        SingleAgentResponder(FakeLLMClient([]), model="test", max_output_tokens=16),
    ]
    assert len(strategies) == 2


def test_runbook_steps_are_paced_so_the_console_can_follow_them() -> None:
    """One pause before each step: here a search, the rule match and the proposal."""
    tools = FakeTools()
    tools.log("orders", "error", "QueuePool limit reached: size 1")
    elapsed = asyncio.run(_timed(RunbookResponder(step_delay=0.05), tools))
    assert tools.proposals and elapsed >= 0.15


async def _timed(responder: RunbookResponder, tools: FakeTools) -> float:
    loop = asyncio.get_running_loop()
    began = loop.time()
    await responder.respond("checkout_error_rate high", tools)
    return loop.time() - began


class _Steps:
    def __init__(self) -> None:
        self.steps: list[StepState] = []

    async def record(self, step: StepState) -> None:
        self.steps.append(step)


class _QuietRun:
    """A run's synchronous tools where no log line matches any rule (as in F5)."""

    run_id = 7

    def search_logs(
        self, query: str, *, service: object, limit: int, **_: object
    ) -> list[dict[str, Any]]:
        return []


def test_when_no_rule_matches_the_runbook_says_so_as_its_last_step() -> None:
    recorder = _Steps()
    responder = RunbookResponder(recorder=recorder)
    tools = AsyncResponderTools(_QuietRun())  # type: ignore[arg-type]
    result = asyncio.run(responder.respond("checkout latency high", tools))
    assert (result.diagnosis, result.status) == (None, "finished")
    last = recorder.steps[-1]
    assert (last.phase, last.tool, last.summary) == ("model_returned", NO_MATCH, NO_MATCH_SUMMARY)
