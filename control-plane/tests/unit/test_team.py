import asyncio
import itertools
import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.bus.events import AlertEvent
from app.commands.base import Command
from app.gate.approval_gate import ApprovalGate
from app.llm.agent_loop import StepState
from app.llm.client import CallMetadata, LLMError, LLMResult
from app.llm.fake_client import FakeLLMClient
from app.responders.alerts import AlertBatch
from app.responders.base import ResponderStrategy
from app.responders.contracts import ResponderResult
from app.responders.multi_agent.team import MAX_CYCLES, TOOL_CALLS, TeamResponder
from app.responders.tools import AsyncResponderTools, ResponderTools
from app.target.fake import FakeTargetClient

POOL_LOG = {
    "id": 2,
    "run_id": 7,
    "service": "orders",
    "recorded_at": "2026-01-01T00:00:05Z",
    "data": {"kind": "log", "level": "error", "message": "QueuePool limit reached"},
}
DENIED = {"status": "denied", "verdict": "deny", "reason": "The pool size looks normal."}
EXECUTED = {"status": "executed", "verdict": "approve", "reason": None}


class Journal:
    def __init__(self) -> None:
        self.steps: list[StepState] = []

    async def record(self, step: StepState) -> None:
        self.steps.append(step)

    def agents(self) -> list[str]:
        return list(dict.fromkeys(step.agent for step in self.steps))


class Alerts:
    def __init__(self, alerts: int = 1) -> None:
        alert = AlertEvent(
            run_id=7,
            service="orders",
            telemetry_id=1,
            metric="checkout_error_rate",
            value=0.3,
            threshold=0.05,
            recorded_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        self.batch = AlertBatch(True, (alert,) * alerts)

    async def read(self, run_id: int) -> AlertBatch:
        return self.batch


def reply(message: str = "", *calls: tuple[str, dict[str, Any]]) -> LLMResult[str]:
    tool_calls = [{"name": name, "arguments": json.dumps(args)} for name, args in calls]
    return LLMResult(
        json.dumps({"message": message, "tool_calls": tool_calls}),
        CallMetadata("test", 1, input_tokens=10, output_tokens=2),
    )


TRIAGE_READ = reply("", ("search_logs", {"query": "pool", "service": "orders"}))
TRIAGE = reply(
    json.dumps(
        {
            "affected_services": ["orders"],
            "evidence_ids": [1, 2],
            "severity": "high",
            "summary": "Orders checkout is failing with pool errors.",
            "routing_reason": "Look at the orders database pool.",
        }
    )
)
SUMMARY = reply('{"reasoning": "Proposed a fix for approval."}')
INCONCLUSIVE = reply(
    json.dumps(
        {
            "status": "inconclusive",
            "root_causes": [],
            "confidence": "low",
            "reasoning": "Not enough evidence.",
            "unresolved_questions": ["Need more logs"],
        }
    )
)


def investigation(cause: str = "The orders database pool is exhausted.") -> LLMResult[str]:
    return reply(
        json.dumps(
            {
                "status": "resolved",
                # Event 2 was verified by triage, so it needs no re-read.
                "root_causes": [
                    {"description": cause, "affected_services": ["orders"], "evidence_ids": [2]}
                ],
                "confidence": "high",
                "reasoning": "Pool errors started with the checkout failures.",
                "unresolved_questions": [],
            }
        )
    )


def propose(command: str = "revert_orders_db_config") -> LLMResult[str]:
    arguments = {
        "cause_index": 0,
        "command": command,
        "risk": "low" if command == "enable_orders_timeout_fallback" else "high",
        "cited_event_ids": [2],
        "reasoning": "This fix addresses the cause.",
    }
    return reply("", ("propose_action", arguments))


def tools(*outcomes: dict[str, Any]) -> AsyncResponderTools:
    """The run's tools; each proposal's decision is the next of ``outcomes``."""
    sync = ResponderTools(7, ApprovalGate(FakeTargetClient()))
    sync.search_logs = MagicMock(return_value=[POOL_LOG])  # type: ignore[method-assign]
    sync.read_metrics = MagicMock(return_value=[])  # type: ignore[method-assign]
    sync.list_deploys = MagicMock(return_value=[])  # type: ignore[method-assign]
    ids = itertools.count(41)

    def submit(command: Command, **_: Any) -> dict[str, Any]:
        return {
            "id": next(ids),
            "command": command.name,
            "risk": command.risk.value,
            "status": "pending",
        }

    sync.propose_action = MagicMock(side_effect=submit)  # type: ignore[method-assign]
    sync.proposal_outcome = MagicMock(side_effect=list(outcomes))  # type: ignore[method-assign]
    return AsyncResponderTools(sync)


async def no_wait(seconds: float) -> None:
    pass


def run(
    replies: list[LLMResult[str] | LLMError],
    scoped: AsyncResponderTools,
    *,
    recovered: Callable[[int], bool] = lambda run_id: True,
    journal: Journal | None = None,
    alerts: Alerts | None = None,
) -> tuple[ResponderResult, FakeLLMClient]:
    client = FakeLLMClient(replies)
    team = TeamResponder(
        client,
        model="test",
        recovered=recovered,
        recorder=journal or Journal(),
        alerts=alerts or Alerts(),
        sleep=no_wait,
    )
    result = asyncio.run(team.respond("checkout_error_rate above 0.05 on orders", scoped))
    return result, client


def proposed(scoped: AsyncResponderTools) -> list[str]:
    calls = scoped.tools.propose_action.call_args_list  # type: ignore[attr-defined]
    return [call.args[0].name for call in calls]


def first_context(client: FakeLLMClient, call: int) -> dict[str, Any]:
    context: dict[str, Any] = json.loads(client.calls[call].prompt)["conversation"][0]["content"]
    return context


def test_one_cycle_when_the_first_fix_works() -> None:
    journal, scoped = Journal(), tools(EXECUTED)
    result, client = run(
        [
            TRIAGE_READ,
            TRIAGE,
            investigation(),
            propose(),
            SUMMARY,
        ],
        scoped,
        journal=journal,
    )
    assert (result.status, result.reason) == ("finished", None)
    assert result.diagnosis == "The orders database pool is exhausted."
    assert result.tool_calls == 2 and len(result.calls) == 5
    assert journal.agents() == ["first_responder", "investigator", "remediator"]
    assert proposed(scoped) == ["revert_orders_db_config"]
    assert not client.replies


def test_a_denied_fix_goes_back_to_the_investigator_with_the_reason() -> None:
    """docs/Example Data Flow.md steps 7-9: wrong fix denied, reason fed back, right fix."""
    scoped = tools(DENIED, EXECUTED)
    result, client = run(
        [
            TRIAGE_READ,
            TRIAGE,
            investigation(),
            propose("revert_orders_db_config"),
            SUMMARY,
            investigation("Inventory is slow, so orders times out."),
            propose("enable_orders_timeout_fallback"),
            SUMMARY,
        ],
        scoped,
    )
    assert result.status == "finished"
    assert result.diagnosis == "Inventory is slow, so orders times out."
    assert proposed(scoped) == ["revert_orders_db_config", "enable_orders_timeout_fallback"]
    assert first_context(client, 5)["previous_attempts"] == [
        {
            "command": "revert_orders_db_config",
            "outcome": "denied",
            "reason": "The pool size looks normal.",
        }
    ]
    assert "previous_attempts" in first_context(client, 6)  # the Remediator sees it too


def test_a_fix_that_ran_but_did_not_help_starts_another_cycle() -> None:
    health = iter([False, True])
    scoped = tools(EXECUTED, EXECUTED)
    result, _ = run(
        [
            TRIAGE_READ,
            TRIAGE,
            investigation(),
            propose("revert_orders_db_config"),
            SUMMARY,
            investigation("Inventory is slow, so orders times out."),
            propose("enable_orders_timeout_fallback"),
            SUMMARY,
        ],
        scoped,
        recovered=lambda run_id: next(health),
    )
    assert result.status == "finished"
    assert len(proposed(scoped)) == 2


def test_a_fix_already_tried_is_never_proposed_again() -> None:
    scoped = tools(DENIED)
    result, _ = run(
        [
            TRIAGE_READ,
            TRIAGE,
            investigation(),
            propose("revert_orders_db_config"),
            SUMMARY,
            investigation(),
            propose("revert_orders_db_config"),  # blocked: denied in cycle 1
            SUMMARY,
        ],
        scoped,
    )
    assert proposed(scoped) == ["revert_orders_db_config"]  # submitted once
    assert result.status == "finished"  # nothing new to try, so the team stops


def test_an_undecided_fix_counts_as_timed_out() -> None:
    pending = {"status": "pending", "verdict": None, "reason": None}
    scoped = tools(*[pending] * 100)
    result, client = run(
        [TRIAGE_READ, TRIAGE, investigation(), propose(), SUMMARY, INCONCLUSIVE, INCONCLUSIVE],
        scoped,
    )
    assert first_context(client, 5)["previous_attempts"][0]["outcome"] == "timed_out"
    assert result.status == "finished"


def test_the_team_stops_after_the_last_cycle() -> None:
    failed = {"status": "failed", "verdict": "approve", "reason": None}
    scoped = tools(*[failed] * MAX_CYCLES)  # a fix that failed on the target may be retried
    result, _ = run(
        [TRIAGE_READ, TRIAGE, *[investigation(), propose(), SUMMARY] * MAX_CYCLES], scoped
    )
    assert len(proposed(scoped)) == MAX_CYCLES
    assert result.status == "budget_exhausted"


def test_each_cycle_gets_its_own_tool_allowance() -> None:
    assert sum(TOOL_CALLS.values()) == 10
    reads = [("search_logs", {"query": "pool"})] * 3
    journal = Journal()
    result, _ = run(
        [reply("", *reads), TRIAGE, *[INCONCLUSIVE] * MAX_CYCLES], tools(), journal=journal
    )
    # Triage asked for 3 reads but has 2; it still gives its assessment, then hands off.
    assert result.tool_calls == TOOL_CALLS["first_responder"]
    assert (result.status, result.reason) == ("finished", None)
    assert journal.agents() == ["first_responder", "investigator"]


def test_an_investigation_that_stays_inconclusive_looks_again_then_proposes_nothing() -> None:
    scoped = tools()
    result, client = run([TRIAGE, *[INCONCLUSIVE] * MAX_CYCLES], scoped)
    assert (result.diagnosis, result.status) == (None, "finished")
    assert proposed(scoped) == []
    assert len(client.calls) == 1 + MAX_CYCLES  # one look per cycle, then it ends
    assert [len(first_context(client, n).get("earlier_looks", [])) for n in (1, 2, 3)] == [0, 1, 2]


def test_an_inconclusive_look_goes_back_to_the_investigator_with_its_open_questions() -> None:
    """Like a failed fix: no supported cause sends the team back instead of ending the run."""
    scoped = tools(EXECUTED)
    result, client = run(
        [TRIAGE_READ, TRIAGE, INCONCLUSIVE, investigation(), propose(), SUMMARY], scoped
    )
    look = first_context(client, 3)["earlier_looks"][0]
    assert look["open_questions"][0] == "Need more logs"
    assert look["reasoning"] == "Not enough evidence."
    assert proposed(scoped) == ["revert_orders_db_config"]
    assert result.status == "finished" and result.diagnosis


def test_no_alerts_means_no_model_calls() -> None:
    result, client = run([], tools(), alerts=Alerts(alerts=0))
    assert (result.diagnosis, result.status, result.calls) == (None, "finished", ())
    assert client.calls == []


def test_a_model_failure_is_reported_with_its_usage() -> None:
    failed = CallMetadata("test", attempts=3, input_tokens=40)
    result, _ = run([LLMError("deadline", failed), *[INCONCLUSIVE] * MAX_CYCLES], tools())
    assert (result.status, result.reason) == ("failed", "llm_error")
    assert result.calls[0] == failed


def test_a_crash_in_a_role_fails_the_responder_instead_of_the_run() -> None:
    result, _ = run([TRIAGE], tools())  # the Investigator gets no scripted reply
    assert (result.status, result.reason) == ("failed", "tool_error")


def test_the_team_needs_run_scoped_tools() -> None:
    team = TeamResponder(
        FakeLLMClient(), model="test", recovered=lambda run_id: True, recorder=Journal()
    )
    with pytest.raises(TypeError, match="AsyncResponderTools"):
        asyncio.run(team.respond("incident", AsyncMock()))


def test_the_team_is_a_responder_strategy() -> None:
    strategy: ResponderStrategy = TeamResponder(
        FakeLLMClient(), model="test", recovered=lambda run_id: True, recorder=Journal()
    )
    assert strategy is not None
