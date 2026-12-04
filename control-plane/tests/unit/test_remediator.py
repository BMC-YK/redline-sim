import asyncio
import json
from typing import Any
from unittest.mock import MagicMock

import pytest

from app.db.models import Action, ActionRisk, ActionStatus, Run, RunMode, RunStatus
from app.gate.approval_gate import ApprovalGate, RunNotAcceptingActionsError
from app.llm.agent_loop import StepState
from app.llm.client import CallMetadata, LLMResult
from app.llm.fake_client import FakeCall, FakeLLMClient
from app.responders.handoff import InvestigationHandoff
from app.responders.multi_agent.remediator import RemediationResult, Remediator
from app.responders.tools import ResponderTools
from app.target.fake import FakeTargetClient


class Clock:
    now = 0.0

    def __call__(self) -> float:
        return self.now


class Journal:
    def __init__(self) -> None:
        self.steps: list[StepState] = []

    async def record(self, step: StepState) -> None:
        self.steps.append(step)


def handoff(**changes: Any) -> InvestigationHandoff:
    return InvestigationHandoff.model_validate_json(
        json.dumps(
            {
                "run_id": 7,
                "recipient": "remediator",
                "status": "resolved",
                "root_causes": [
                    {
                        "description": "Orders pool misconfigured",
                        "affected_services": ["orders"],
                        "evidence_ids": [2, 5],
                    }
                ],
                "affected_services": ["orders"],
                "alert_ids": [1],
                "prior_evidence_ids": [1],
                "evidence_ids": [2, 5],
                "confidence": "high",
                "reasoning": "Pool errors match config",
                "unresolved_questions": [],
                "prior_loop_id": "triage-loop",
                "loop_id": "invest-loop",
                "stop_reason": "completed",
                **changes,
            }
        )
    )


def proposal(**changes: Any) -> dict[str, str]:
    return {
        "name": "propose_action",
        "arguments": json.dumps(
            {
                "cause_index": 0,
                "command": "revert_orders_db_config",
                "risk": "high",
                "cited_event_ids": [2, 5],
                "reasoning": "Restore the misconfigured Orders pool",
                **changes,
            }
        ),
    }


def reply(*calls: dict[str, str], message: str | None = None) -> LLMResult[str]:
    return LLMResult(
        json.dumps(
            {"message": message or '{"reasoning":"Submitted for approval"}', "tool_calls": calls}
        ),
        CallMetadata("test", 1, input_tokens=10, output_tokens=2),
    )


def make(client: FakeLLMClient, journal: Journal, **options: Any) -> Remediator:
    tools = ResponderTools(7, ApprovalGate(FakeTargetClient()))
    tools.propose_action = MagicMock(  # type: ignore[method-assign]
        return_value={
            "id": 42,
            "command": "revert_orders_db_config",
            "risk": "high",
            "status": "pending",
        }
    )
    return Remediator(
        client,
        journal,
        tools,
        model="test",
        token_budget=options.pop("token_budget", 1000),
        **options,
    )


def test_proposal_uses_real_responder_tools_and_gate_without_direct_mutation() -> None:
    journal = Journal()
    client = FakeLLMClient([reply(proposal()), reply()])
    agent = make(client, journal, clock=Clock())
    target = FakeTargetClient()
    sessions = MagicMock()
    db = sessions.begin.return_value.__enter__.return_value
    db.get.return_value = Run(id=7, status=RunStatus.running, mode=RunMode.training)
    db.scalars.return_value = [2, 5]
    saved: list[Action] = []

    def add(action: Action) -> None:
        assert journal.steps[-1].phase == "tool_requested"
        action.id = 42
        saved.append(action)

    db.add.side_effect = add
    agent.tools = ResponderTools(7, ApprovalGate(target), sessions)
    result = asyncio.run(agent.run(handoff()))
    assert result.status == "pending_approval" and target.received == []
    assert saved[0].risk is ActionRisk.high and saved[0].cited_event_ids == [2, 5]
    assert saved[0].command == "revert_orders_db_config" and saved[0].settings == {}
    assert result.proposals[0].action_id == 42
    assert result.proposals[0].gate_status is ActionStatus.pending
    assert result.prior_loop_id == "invest-loop" and result.loop_id == journal.steps[0].loop_id
    assert RemediationResult.model_validate_json(journal.steps[-1].snapshot) == result
    prompt = json.loads(client.calls[0].prompt)
    assert prompt["conversation"][0]["content"]["investigation"] == handoff().model_dump(
        mode="json"
    )
    assert {t["name"] for t in prompt["tools"]} == {
        "service_overview",
        "search_logs",
        "read_metrics",
        "list_deploys",
        "propose_action",
    }
    sessions.begin.return_value.__exit__.assert_called_once_with(None, None, None)


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "inconclusive", "recipient": None},
        {"root_causes": []},
        {"confidence": "low"},
        {"unresolved_questions": ["conflicting evidence"]},
        {"evidence_ids": []},
        {"stop_reason": "token_budget"},
    ],
)
def test_inconclusive_input_skips_model(changes: dict[str, Any]) -> None:
    client = FakeLLMClient()
    result = asyncio.run(make(client, Journal()).run(handoff(**changes)))
    assert result.status == "inconclusive" and result.loop_id is None
    assert not client.calls and not result.proposals


@pytest.mark.parametrize(
    "changes",
    [
        {"risk": "low"},
        {"cited_event_ids": [999]},
        {"cause_index": 9},
        {"command": "disable_leak_and_restart"},
    ],
)
def test_invalid_proposal_blocked_before_gate(changes: dict[str, Any]) -> None:
    agent = make(FakeLLMClient([reply(proposal(**changes)), reply()]), Journal())
    result = asyncio.run(agent.run(handoff()))
    assert result.status == "escalated" and result.proposals[0].outcome == "blocked"
    agent.tools.propose_action.assert_not_called()  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "gate_status,expected",
    [
        ("pending", "pending_approval"),
        ("executed", "executed"),
        ("denied", "escalated"),
        ("cancelled", "escalated"),
        ("failed", "escalated"),
    ],
)
def test_gate_status_is_authoritative(gate_status: str, expected: str) -> None:
    agent = make(FakeLLMClient([reply(proposal()), reply()]), Journal())
    agent.tools.propose_action.return_value["status"] = gate_status  # type: ignore[attr-defined]
    result = asyncio.run(agent.run(handoff()))
    assert result.status == expected
    assert result.proposals[0].gate_status == ActionStatus(gate_status)


@pytest.mark.parametrize(
    "error,outcome",
    [
        (RunNotAcceptingActionsError("stopped"), "blocked"),
        (RuntimeError("secret"), "unknown"),
    ],
)
def test_gate_failure_is_sanitized_and_not_retried(error: Exception, outcome: str) -> None:
    agent = make(FakeLLMClient([reply(proposal(), proposal()), reply()]), Journal())
    agent.tools.propose_action.side_effect = error  # type: ignore[attr-defined]
    result = asyncio.run(agent.run(handoff()))
    assert result.proposals[0].outcome == outcome and result.status == "escalated"
    assert "secret" not in result.model_dump_json()
    agent.tools.propose_action.assert_called_once()  # type: ignore[attr-defined]


def test_invalid_summary_preserves_actual_action() -> None:
    result = asyncio.run(
        make(FakeLLMClient([reply(proposal()), reply(message="not JSON")]), Journal()).run(
            handoff()
        )
    )
    assert result.status == "escalated" and result.proposals[0].action_id == 42


@pytest.mark.parametrize("stop", ["tool_limit", "timeout", "token_budget"])
def test_limits_without_sleeping(stop: str) -> None:
    clock = Clock()

    class TimedClient(FakeLLMClient):
        def _next(self, call: FakeCall) -> LLMResult[str]:
            if stop == "timeout":
                clock.now = 300
            return super()._next(call)

    calls = [{"name": "execute_command", "arguments": "{}"}] * 16
    # tool_limit: the wrap-up call asks for tools again.
    client = TimedClient([reply(*calls)] * 2 if stop == "tool_limit" else [reply(proposal())])
    agent = make(
        client, Journal(), clock=clock, token_budget=12 if stop == "token_budget" else 1000
    )
    result = asyncio.run(agent.run(handoff()))
    assert result.status == "escalated" and result.stop_reason == stop
    assert not result.proposals
    agent.tools.propose_action.assert_not_called()  # type: ignore[attr-defined]


def test_budget_stop_after_submission_keeps_pending_action() -> None:
    agent = make(
        FakeLLMClient([reply(proposal()), reply({"name": "search_logs", "arguments": "{}"})]),
        Journal(),
        token_budget=24,
    )
    result = asyncio.run(agent.run(handoff()))
    assert result.stop_reason == "token_budget" and result.status == "escalated"
    assert (
        result.proposals[0].action_id == 42
        and result.proposals[0].gate_status is ActionStatus.pending
    )


def test_wrong_run_rejected_before_llm() -> None:
    client = FakeLLMClient()
    with pytest.raises(ValueError, match="investigation run"):
        asyncio.run(make(client, Journal()).run(handoff(run_id=8)))
    assert not client.calls


def test_repeated_pending_proposal_only_submits_once() -> None:
    agent = make(FakeLLMClient([reply(proposal(), proposal()), reply()]), Journal())
    result = asyncio.run(agent.run(handoff()))
    assert result.status == "pending_approval" and len(result.proposals) == 1
    agent.tools.propose_action.assert_called_once()  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "call",
    [
        {"name": "propose_action", "arguments": "not JSON"},
        proposal(command="inject_fault"),
        proposal(cited_event_ids=[]),
    ],
)
def test_malformed_or_unknown_command_cannot_reach_gate(call: dict[str, str]) -> None:
    agent = make(FakeLLMClient([reply(call), reply()]), Journal())
    result = asyncio.run(agent.run(handoff()))
    assert result.status == "escalated" and not result.proposals
    agent.tools.propose_action.assert_not_called()  # type: ignore[attr-defined]


def test_two_causes_with_the_same_remedy_submit_it_once() -> None:
    causes = [
        {
            "description": "Orders pool shrunk to one connection",
            "affected_services": ["orders"],
            "evidence_ids": [2],
        },
        {
            "description": "Orders connections are held and never returned",
            "affected_services": ["orders"],
            "evidence_ids": [5],
        },
    ]
    agent = make(
        FakeLLMClient(
            [
                reply(proposal(cited_event_ids=[2]), proposal(cause_index=1, cited_event_ids=[5])),
                reply(),
            ]
        ),
        Journal(),
    )
    result = asyncio.run(agent.run(handoff(root_causes=causes)))
    agent.tools.propose_action.assert_called_once()  # type: ignore[attr-defined]
    assert len(result.proposals) == 1
    # The one fix covers both causes, so the remediation is complete and awaiting approval.
    assert result.status == "pending_approval"


def test_a_fix_already_tried_this_run_is_blocked_before_the_gate() -> None:
    agent = make(FakeLLMClient([reply(proposal()), reply()]), Journal())
    tried = [{"command": "revert_orders_db_config", "outcome": "denied", "reason": "Pool is fine"}]
    result = asyncio.run(agent.run(handoff(), tried))  # type: ignore[arg-type]
    agent.tools.propose_action.assert_not_called()  # type: ignore[attr-defined]
    assert result.proposals[0].outcome == "blocked"
    assert result.status == "escalated"
