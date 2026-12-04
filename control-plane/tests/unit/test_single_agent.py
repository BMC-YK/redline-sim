import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock

from app.llm.agent_loop import StepState
from app.llm.client import CallMetadata, LLMError, LLMResult
from app.llm.fake_client import FakeLLMClient
from app.responders.contracts import ResponderLimits
from app.responders.single_agent import SingleAgentResponder
from app.responders.tools import AsyncResponderTools


def test_single_agent_investigates_proposes_and_finishes() -> None:
    fake = FakeLLMClient(
        [
            '{"action":{"kind":"search_logs","reason":"Errors?","query":"pool","service":"orders","level":null}}',
            '{"action":{"kind":"propose_fix","command":"revert_orders_db_config",'
            '"reasoning":"Pool exhaustion in Orders","cited_event_ids":[7]}}',
            '{"action":{"kind":"finish","diagnosis":"Orders pool exhaustion"}}',
        ]
    )
    tools = AsyncMock()
    tools.search_logs.return_value = [{"id": 7, "message": "pool exhausted"}]
    tools.propose_fix.return_value = "pending"
    responder = SingleAgentResponder(fake, model="test", max_output_tokens=128)

    result = asyncio.run(responder.respond("Checkout is failing", tools))

    assert result.status == "finished"
    assert result.diagnosis == "Orders pool exhaustion"
    assert result.tool_calls == 2
    assert len(result.calls) == 3
    tools.search_logs.assert_awaited_once_with(
        "pool", service="orders", limit=10, level=None, match="any"
    )
    tools.propose_fix.assert_awaited_once_with(
        "revert_orders_db_config", reasoning="Pool exhaustion in Orders", cited_event_ids=[7]
    )
    history = json.loads(fake.calls[-1].prompt)["history"]
    assert history[-1]["status"] == "pending"


def test_single_agent_rejects_unseen_evidence_and_unapproved_fixes() -> None:
    fake = FakeLLMClient(
        [
            '{"action":{"kind":"propose_fix","command":"revert_orders_db_config",'
            '"reasoning":"Unseen evidence","cited_event_ids":[99]}}',
            '{"action":{"kind":"search_logs","reason":"Scan","query":"","service":null,"level":null}}',
            '{"action":{"kind":"propose_fix","command":"unexpected",'
            '"reasoning":"Unapproved fix","cited_event_ids":[7]}}',
            '{"action":{"kind":"finish","diagnosis":"Not enough evidence."}}',
        ]
    )
    tools = AsyncMock()
    tools.search_logs.return_value = [{"id": 7, "message": "pool exhausted"}]
    responder = SingleAgentResponder(
        fake, model="test", max_output_tokens=128, limits=ResponderLimits(max_tool_calls=2)
    )

    result = asyncio.run(responder.respond("Checkout is failing", tools))

    # Both bad proposals were refused without spending a tool call.
    assert result.status == "finished"
    assert result.tool_calls == 1
    tools.propose_fix.assert_not_awaited()


def test_single_agent_enforces_tool_budget() -> None:
    log_read = (
        '{"action":{"kind":"search_logs","reason":"Scan","query":"","service":null,"level":null}}'
    )
    fake = FakeLLMClient([log_read, log_read])
    tools = AsyncMock()
    tools.search_logs.return_value = []
    responder = SingleAgentResponder(
        fake, model="test", max_output_tokens=128, limits=ResponderLimits(max_tool_calls=1)
    )

    result = asyncio.run(responder.respond("Checkout is failing", tools))

    assert result.status == "budget_exhausted"
    assert result.tool_calls == tools.search_logs.await_count == 1
    assert json.loads(fake.calls[-1].prompt)["remaining_tool_calls"] == 0


def test_failure_keeps_prior_usage_and_shows_the_targets_deploy_lines() -> None:
    failed = CallMetadata("test", attempts=1, input_tokens=10)
    fake = FakeLLMClient(
        [
            '{"action":{"kind":"list_deploys","reason":"Deploy?","service":"storefront"}}',
            LLMError("refused", failed),
        ]
    )
    tools = AsyncMock()
    tools.list_deploys.return_value = [
        {"id": 11, "data": {"kind": "log", "message": "deploy: storefront version broken"}},
        {"id": 12, "data": {"kind": "log", "message": "unrelated line", "secret": "x"}},
    ]
    responder = SingleAgentResponder(fake, model="test", max_output_tokens=128)
    result = asyncio.run(responder.respond("Checkout failing", tools))
    assert result.status == "failed" and result.reason == "llm_error"
    assert result.tool_calls == 1 and len(result.calls) == 2 and result.calls[-1] == failed
    evidence = json.loads(fake.calls[-1].prompt)["history"][0]["evidence"]
    # The target's deploy line is shown; anything else from the row is not.
    assert evidence == [{"id": 11, "message": "deploy: storefront version broken"}]


def test_duplicate_fix_and_metadata_only_evidence_do_not_reach_gate() -> None:
    def proposal(ident: int) -> str:
        return json.dumps(
            {
                "action": {
                    "kind": "propose_fix",
                    "command": "revert_orders_db_config",
                    "reasoning": "Pool evidence",
                    "cited_event_ids": [ident],
                }
            }
        )

    fake = FakeLLMClient(
        [
            '{"action":{"kind":"search_logs","reason":"Scan","query":"","service":null,"level":null}}',
            proposal(8),
            proposal(7),
            proposal(7),
            '{"action":{"kind":"finish","diagnosis":"Pool exhaustion"}}',
        ]
    )
    tools = AsyncMock()
    tools.search_logs.return_value = [
        {"id": 7, "message": "pool exhausted"},
        {"id": 8, "service": "orders"},
    ]
    tools.propose_fix.return_value = "pending"
    responder = SingleAgentResponder(fake, model="test", max_output_tokens=128)
    result = asyncio.run(responder.respond("Checkout failing", tools))
    assert result.status == "finished" and result.tool_calls == 2
    tools.propose_fix.assert_awaited_once_with(
        "revert_orders_db_config", reasoning="Pool evidence", cited_event_ids=[7]
    )


class RecordingRecorder:
    def __init__(self) -> None:
        self.steps: list[StepState] = []

    async def record(self, step: StepState) -> None:
        self.steps.append(step)


class RunTools:
    """The synchronous ResponderTools surface AsyncResponderTools wraps, for run 42."""

    run_id = 42

    def search_logs(
        self, query: str, *, service: object, limit: int, **_: object
    ) -> list[dict[str, Any]]:
        return [{"id": 7, "data": {"message": "pool exhausted", "level": "error"}}]

    def propose_action(self, command: object, **_: object) -> dict[str, Any]:
        return {"status": "pending"}


def test_a_runs_model_replies_and_tool_calls_are_journaled_as_agent_steps() -> None:
    usage = CallMetadata("test", attempts=1, input_tokens=5, output_tokens=2)
    fake = FakeLLMClient(
        [
            LLMResult(
                '{"action":{"kind":"search_logs","reason":"Look for pool exhaustion",'
                '"query":"pool","service":null,"level":null}}',
                usage,
            ),
            '{"action":{"kind":"propose_fix","command":"revert_orders_db_config",'
            '"reasoning":"Pool exhaustion","cited_event_ids":[7]}}',
            '{"action":{"kind":"finish","diagnosis":"Orders pool exhaustion"}}',
        ]
    )
    recorder = RecordingRecorder()
    responder = SingleAgentResponder(fake, model="test", max_output_tokens=128, recorder=recorder)

    result = asyncio.run(responder.respond("Checkout is failing", AsyncResponderTools(RunTools())))  # type: ignore[arg-type]

    assert result.status == "finished"
    steps = [(s.phase, s.tool, s.summary) for s in recorder.steps]
    assert steps == [
        ("model_returned", "model", "Look for pool exhaustion"),
        ("tool_requested", "search_logs", "query='pool' service=None"),
        ("tool_returned", "search_logs", "1 events"),
        ("model_returned", "model", "Pool exhaustion"),
        ("tool_requested", "propose_fix", "revert_orders_db_config"),
        ("tool_returned", "propose_fix", "pending"),
        ("model_returned", "model", "Orders pool exhaustion"),
    ]
    assert {s.run_id for s in recorder.steps} == {42}
    assert [s.sequence for s in recorder.steps] == list(range(1, 8))
    assert recorder.steps[0].metadata == usage


def test_other_tools_are_not_journaled() -> None:
    fake = FakeLLMClient(['{"action":{"kind":"finish","diagnosis":"Nothing found"}}'])
    recorder = RecordingRecorder()
    responder = SingleAgentResponder(fake, model="test", max_output_tokens=128, recorder=recorder)
    asyncio.run(responder.respond("Checkout is failing", AsyncMock()))
    assert recorder.steps == []


def test_the_run_token_budget_stops_the_agent_and_caps_each_reply() -> None:
    log_read = (
        '{"action":{"kind":"search_logs","reason":"Scan","query":"","service":null,"level":null}}'
    )
    other_read = log_read.replace('"query":""', '"query":"pool"')  # a repeat would be refused
    heavy = CallMetadata("test", attempts=1, input_tokens=80, output_tokens=15)
    fake = FakeLLMClient([LLMResult(log_read, heavy), LLMResult(other_read, heavy)])
    tools = AsyncMock()
    tools.search_logs.return_value = []
    responder = SingleAgentResponder(
        fake, model="test", max_output_tokens=128, limits=ResponderLimits(token_budget=100)
    )

    result = asyncio.run(responder.respond("Checkout is failing", tools))

    assert (result.status, result.reason) == ("budget_exhausted", "token_budget")
    assert [call.max_output_tokens for call in fake.calls] == [100, 5]
    assert tools.search_logs.await_count == 2


def test_repeating_the_same_read_costs_no_tool_call() -> None:
    shape = '{"action":{"kind":"search_logs","reason":"%s","query":"%s","service":"orders",'
    read = (shape % ("Scan", "Pool  Error")) + '"level":"error"}}'
    again = (shape % ("Again", "pool error")) + '"level":"error"}}'  # same read, other words
    fake = FakeLLMClient([read, again, '{"action":{"kind":"finish","diagnosis":"Orders pool."}}'])
    tools = AsyncMock()
    tools.search_logs.return_value = [{"id": 7, "message": "pool exhausted"}]
    responder = SingleAgentResponder(fake, model="test", max_output_tokens=128)
    result = asyncio.run(responder.respond("Checkout is failing", tools))
    assert (result.status, result.tool_calls) == ("finished", 1)
    assert tools.search_logs.await_count == 1
    assert (
        "already made this exact read" in json.loads(fake.calls[-1].prompt)["history"][-1]["error"]
    )


def test_the_agent_sees_what_each_remediation_fixes() -> None:
    fake = FakeLLMClient(['{"action":{"kind":"finish","diagnosis":"Nothing found."}}'])
    responder = SingleAgentResponder(fake, model="test", max_output_tokens=128)
    asyncio.run(responder.respond("Checkout is failing", AsyncMock()))
    menu = json.loads(fake.calls[0].prompt)["approved_remediations"]
    assert {"command": "restart_redis", "fixes": "Storefront's Redis cache outage"} in menu
