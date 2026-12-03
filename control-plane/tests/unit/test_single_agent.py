import asyncio
import json
from unittest.mock import AsyncMock

from app.llm.client import CallMetadata, LLMError
from app.llm.fake_client import FakeLLMClient
from app.responders.contracts import ResponderLimits
from app.responders.single_agent import SingleAgentResponder


def test_single_agent_investigates_proposes_and_finishes() -> None:
    fake = FakeLLMClient(
        [
            '{"action":{"kind":"search_logs","query":"pool","service":"orders"}}',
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
    tools.search_logs.assert_awaited_once_with("pool", service="orders", limit=10)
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
            '{"action":{"kind":"search_logs","query":"","service":null}}',
            '{"action":{"kind":"propose_fix","command":"unexpected",'
            '"reasoning":"Unapproved fix","cited_event_ids":[7]}}',
        ]
    )
    tools = AsyncMock()
    tools.search_logs.return_value = [{"id": 7, "message": "pool exhausted"}]
    responder = SingleAgentResponder(
        fake, model="test", max_output_tokens=128, limits=ResponderLimits(max_tool_calls=2)
    )

    result = asyncio.run(responder.respond("Checkout is failing", tools))

    assert result.status == "budget_exhausted"
    assert result.tool_calls == 1
    tools.propose_fix.assert_not_awaited()


def test_single_agent_enforces_tool_budget() -> None:
    log_read = '{"action":{"kind":"search_logs","query":"","service":null}}'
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
        ['{"action":{"kind":"list_deploys","service":"storefront"}}', LLMError("refused", failed)]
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
            '{"action":{"kind":"search_logs","query":"","service":null}}',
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
