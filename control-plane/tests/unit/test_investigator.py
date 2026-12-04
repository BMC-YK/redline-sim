import asyncio
import json
from typing import Any
from unittest.mock import MagicMock

import pytest

from app.gate.approval_gate import ApprovalGate
from app.llm.agent_loop import StepState
from app.llm.client import CallMetadata, LLMError, LLMResult
from app.llm.fake_client import FakeCall, FakeLLMClient
from app.responders.handoff import HandoffRouter, IncidentHandoff, InvestigationHandoff
from app.responders.multi_agent.investigator import Investigator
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


class Remediator:
    def __init__(self, journal: Journal) -> None:
        self.journal = journal
        self.received: list[InvestigationHandoff] = []

    async def handle_investigation(self, handoff: InvestigationHandoff) -> None:
        assert self.journal.steps[-1].phase == "handoff"
        self.received.append(handoff)


def handoff(**changes: Any) -> IncidentHandoff:
    return IncidentHandoff.model_validate(
        {
            "run_id": 7,
            "recipient": "investigator",
            "status": "ready",
            "affected_services": ["orders"],
            "alert_ids": [1],
            "evidence_ids": [1, 99],
            "severity": "high",
            "summary": "Orders errors",
            "routing_reason": "Find the cause",
            "loop_id": "first-loop",
            "stop_reason": "completed",
            **changes,
        }
    )


def event(id: int, data: dict[str, Any], run_id: int = 7) -> dict[str, Any]:
    return {
        "id": id,
        "run_id": run_id,
        "service": "orders",
        "recorded_at": "2026-01-01T00:00:00Z",
        "data": data,
    }


def assessment(**changes: Any) -> str:
    return json.dumps(
        {
            "status": "resolved",
            "root_causes": [
                {
                    "description": "Pool reduced to one connection",
                    "affected_services": ["orders"],
                    "evidence_ids": [2, 5],
                }
            ],
            "confidence": "high",
            "reasoning": "Pool errors corroborate saved configuration.",
            "unresolved_questions": [],
            **changes,
        }
    )


def reply(message: str = "", calls: list[dict[str, str]] | None = None) -> LLMResult[str]:
    return LLMResult(
        json.dumps({"message": message, "tool_calls": calls or []}),
        CallMetadata("test", 1, input_tokens=10, output_tokens=2),
    )


def reads() -> LLMResult[str]:
    return reply(
        calls=[
            {"name": name, "arguments": args}
            for name, args in (
                ("search_logs", "{}"),
                ("read_metrics", "{}"),
                ("list_deploys", "{}"),
            )
        ]
    )


def make(client: FakeLLMClient, journal: Journal, **options: Any) -> Investigator:
    tools = ResponderTools(7, ApprovalGate(FakeTargetClient()))
    tools.search_logs = MagicMock(  # type: ignore[method-assign]
        return_value=[
            event(
                2,
                {
                    "kind": "log",
                    "level": "error",
                    "message": "Pool exhausted",
                },
            )
        ]
    )
    tools.read_metrics = MagicMock(  # type: ignore[method-assign]
        return_value=[
            event(
                3,
                {
                    "kind": "metric",
                    "name": "checkout_error_rate",
                    "value": 0.3,
                },
            )
        ]
    )
    tools.list_deploys = MagicMock(  # type: ignore[method-assign]
        return_value=[
            event(
                4,
                {
                    "kind": "log",
                    "level": "info",
                    "message": "Deploy",
                    "context": {"kind": "deploy", "version": "v2"},
                },
            ),
            event(5, {"kind": "log", "level": "info", "message": "deploy: orders version v2"}),
        ]
    )
    tools.propose_action = MagicMock()  # type: ignore[method-assign]
    return Investigator(
        client,
        journal,
        tools,
        model="test",
        token_budget=options.pop("token_budget", 1000),
        **options,
    )


def test_reads_diagnoses_and_dispatches_persisted_handoff() -> None:
    journal = Journal()
    remediator = Remediator(journal)
    client = FakeLLMClient([reads(), reply(assessment())])
    investigator = make(client, journal, clock=Clock(), remediator=remediator)
    result = asyncio.run(investigator.run(handoff()))
    assert result.status == "resolved" and result.recipient == "remediator"
    assert result.root_causes[0].evidence_ids == (2, 5)
    assert result.evidence_ids == (1, 2, 3, 4, 5, 99)  # triage's 1 and 99 stay verified
    assert result.prior_evidence_ids == (1, 99) and result.alert_ids == (1,)
    assert result.prior_loop_id == "first-loop" and result.loop_id == journal.steps[0].loop_id
    assert result.affected_services == ("orders",) and result.confidence == "high"
    assert remediator.received == [result]
    assert InvestigationHandoff.model_validate_json(journal.steps[-1].snapshot) == result
    prompt = json.loads(client.calls[0].prompt)
    assert prompt["conversation"][0]["content"]["handoff"] == handoff().model_dump(mode="json")
    assert {t["name"] for t in prompt["tools"]} == {
        "service_overview",
        "search_logs",
        "read_metrics",
        "list_deploys",
    }
    assert journal.steps[0].agent == "investigator"
    assert not investigator.tools.propose_action.called  # type: ignore[attr-defined]


def test_compatible_with_first_responder_router() -> None:
    journal = Journal()
    remediator = Remediator(journal)
    agent = make(FakeLLMClient([reads(), reply(assessment())]), journal, remediator=remediator)
    asyncio.run(HandoffRouter({"investigator": agent}).dispatch(handoff()))
    assert len(remediator.received) == 1


@pytest.mark.parametrize(
    "message",
    [
        "not JSON",
        "{}",
        assessment(root_causes=[]),
        assessment(confidence="low"),
        assessment(unresolved_questions=["Deployment evidence conflicts with config"]),
        assessment(status="inconclusive", root_causes=[], unresolved_questions=["Missing logs"]),
        assessment(
            root_causes=[
                {"description": "Unknown", "affected_services": ["orders"], "evidence_ids": [404]}
            ]
        ),
        assessment(
            root_causes=[
                {"description": "Unknown", "affected_services": ["inventory"], "evidence_ids": [2]}
            ]
        ),
    ],
)
def test_invalid_or_inconclusive_output_never_dispatches(message: str) -> None:
    journal = Journal()
    remediator = Remediator(journal)
    result = asyncio.run(
        make(FakeLLMClient([reads(), reply(message)]), journal, remediator=remediator).run(
            handoff()
        )
    )
    assert result.status == "inconclusive" and result.recipient is None
    assert result.root_causes == () and result.unresolved_questions
    assert result.evidence_ids == (1, 2, 3, 4, 5, 99) and remediator.received == []


@pytest.mark.parametrize(
    "stop", ["tool_limit", "timeout", "token_budget", "llm_error", "usage_unavailable"]
)
def test_early_limits_and_model_errors(stop: str) -> None:
    clock = Clock()

    class TimedClient(FakeLLMClient):
        def _next(self, call: FakeCall) -> LLMResult[str]:
            if stop == "timeout":
                clock.now = 300
            return super()._next(call)

    response: str | LLMResult[str] | LLMError = reply(assessment())
    if stop == "tool_limit":
        response = reply(calls=[{"name": "propose_action", "arguments": "{}"}] * 16)
    elif stop == "token_budget":  # over budget and asking for more: a final answer is kept
        response = reply(calls=[{"name": "search_logs", "arguments": "{}"}])
    elif stop == "llm_error":
        response = "malformed envelope"
    elif stop == "usage_unavailable":
        response = reply(assessment()).output
    journal = Journal()
    remediator = Remediator(journal)
    agent = make(
        TimedClient([response, response] if stop == "tool_limit" else [response]),
        journal,
        clock=clock,
        remediator=remediator,
        token_budget=12 if stop == "token_budget" else 1000,
    )
    result = asyncio.run(agent.run(handoff()))
    assert result.stop_reason == stop and result.status == "inconclusive"
    assert result.loop_id == journal.steps[0].loop_id and result.prior_loop_id == "first-loop"
    assert result.root_causes == () and remediator.received == []
    assert not agent.tools.propose_action.called  # type: ignore[attr-defined]


def test_partial_evidence_preserved_at_token_limit() -> None:
    result = asyncio.run(
        make(FakeLLMClient([reads(), reads()]), Journal(), token_budget=24).run(handoff())
    )
    assert result.stop_reason == "token_budget" and result.evidence_ids == (1, 2, 3, 4, 5, 99)
    assert result.root_causes == ()


def test_a_finished_investigation_over_the_token_budget_still_reaches_the_remediator() -> None:
    """Runs 49 to 51: the 4th call went over 15k and the finished answer was thrown away."""
    journal = Journal()
    remediator = Remediator(journal)
    result = asyncio.run(
        make(
            FakeLLMClient([reads(), reply(assessment())]),
            journal,
            token_budget=24,
            remediator=remediator,
        ).run(handoff())
    )
    assert result.stop_reason == "completed" and result.status == "resolved"
    assert remediator.received == [result]


def test_unexplained_service_keeps_investigation_inconclusive() -> None:
    result = asyncio.run(
        make(FakeLLMClient([reads(), reply(assessment())]), Journal()).run(
            handoff(affected_services=["orders", "inventory"])
        )
    )
    assert result.status == "inconclusive" and result.recipient is None
    assert result.affected_services == ("inventory", "orders")
    assert "Some affected services remain unexplained." in result.unresolved_questions


def test_cross_run_evidence_is_dropped_and_the_cause_keeps_what_was_verified() -> None:
    agent = make(FakeLLMClient([reads(), reply(assessment())]), Journal())
    agent.tools.list_deploys = MagicMock(  # type: ignore[method-assign]
        return_value=[event(5, {"kind": "log", "level": "info", "message": "Other"}, run_id=999)]
    )
    result = asyncio.run(agent.run(handoff()))
    assert 5 not in result.evidence_ids
    assert result.status == "resolved" and result.root_causes[0].evidence_ids == (2,)


def test_a_cause_in_a_dependency_explains_the_services_that_call_it() -> None:
    """Triage lists every alerting service; Orders failing explains Storefront's alerts."""
    result = asyncio.run(
        make(FakeLLMClient([reads(), reply(assessment())]), Journal()).run(
            handoff(affected_services=["orders", "storefront"])
        )
    )
    assert result.status == "resolved" and result.recipient == "remediator"
    assert result.affected_services == ("orders", "storefront")


def test_a_stray_service_or_citation_is_trimmed_not_fatal() -> None:
    cause = {
        "description": "Pool reduced to one connection",
        "affected_services": ["orders", "inventory"],  # nothing read shows inventory
        "evidence_ids": [2, 5, 12345],  # 12345 was never read
    }
    result = asyncio.run(
        make(FakeLLMClient([reads(), reply(assessment(root_causes=[cause]))]), Journal()).run(
            handoff()
        )
    )
    assert result.status == "resolved"
    assert result.root_causes[0].affected_services == ("orders",)
    assert result.root_causes[0].evidence_ids == (2, 5)


def test_handoff_persistence_failure_prevents_dispatch() -> None:
    class FailingJournal(Journal):
        async def record(self, step: StepState) -> None:
            if step.phase == "handoff":
                raise RuntimeError("unavailable")
            await super().record(step)

    journal = FailingJournal()
    remediator = Remediator(journal)
    with pytest.raises(RuntimeError, match="unavailable"):
        asyncio.run(
            make(FakeLLMClient([reads(), reply(assessment())]), journal, remediator=remediator).run(
                handoff()
            )
        )
    assert not remediator.received


@pytest.mark.parametrize(
    "changes",
    [{"run_id": 8}, {"recipient": "remediator"}, {"status": "no_alerts", "recipient": None}],
)
def test_invalid_input_rejected_before_llm(changes: dict[str, Any]) -> None:
    client = FakeLLMClient()
    with pytest.raises(ValueError):
        asyncio.run(make(client, Journal()).run(handoff(**changes)))
    assert client.calls == []


def test_an_older_triage_citation_is_accepted_without_rereading_it() -> None:
    """Triage verified event 99; a newer page of results no longer returns it, and the
    investigation can still cite it."""
    cause = {
        "description": "Pool reduced to one connection",
        "affected_services": ["orders"],
        "evidence_ids": [99, 5],
    }
    result = asyncio.run(
        make(FakeLLMClient([reads(), reply(assessment(root_causes=[cause]))]), Journal()).run(
            handoff()
        )
    )
    assert result.status == "resolved"
    assert result.root_causes[0].evidence_ids == (99, 5)
    assert 99 in result.evidence_ids


def test_triages_events_can_be_cited_and_the_fix_catalog_is_sent() -> None:
    """The Investigator starts from what triage read, and gets the failure types the approved
    fixes address (the single agent always had them)."""
    pool = event(42, {"kind": "log", "level": "error", "message": "QueuePool limit reached"})
    cause = {
        "description": "Pool reduced to one connection",
        "affected_services": ["orders"],
        "evidence_ids": [42],
    }
    client = FakeLLMClient([reply(assessment(root_causes=[cause]))])  # no reads at all
    result = asyncio.run(make(client, Journal()).run(handoff(evidence=[pool])))
    assert result.status == "resolved" and result.root_causes[0].evidence_ids == (42,)
    context = json.loads(client.calls[0].prompt)["conversation"][0]["content"]
    assert context["handoff"]["evidence"][0]["id"] == 42
    catalog = {item["command"] for item in context["fix_catalog"]}
    assert {"revert_orders_db_config", "disable_leak_and_restart"} <= catalog
    assert "true_cause" not in json.dumps(context)  # operator knowledge, not the answer key


def test_an_earlier_looks_events_can_be_cited_without_reading_them_again() -> None:
    oom = event(77, {"kind": "log", "level": "error", "message": "out of memory"})
    cause = {
        "description": "Memory leak",
        "affected_services": ["orders"],
        "evidence_ids": [77],
    }
    look = {"reasoning": "Not sure yet.", "open_questions": ["Restarts?"], "evidence": [oom]}
    client = FakeLLMClient([reply(assessment(root_causes=[cause]))])
    result = asyncio.run(make(client, Journal()).run(handoff(), (), [look]))  # type: ignore[list-item]
    assert result.status == "resolved" and result.root_causes[0].evidence_ids == (77,)


def test_an_id_neither_read_nor_verified_by_triage_is_still_rejected() -> None:
    cause = {
        "description": "Pool reduced to one connection",
        "affected_services": ["orders"],
        "evidence_ids": [12345],
    }
    result = asyncio.run(
        make(FakeLLMClient([reads(), reply(assessment(root_causes=[cause]))]), Journal()).run(
            handoff()
        )
    )
    assert result.status == "inconclusive" and result.root_causes == ()
