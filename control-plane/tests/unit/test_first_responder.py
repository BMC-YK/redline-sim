import asyncio
import json
from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock

import pytest

from app.bus.events import AlertEvent, Service
from app.db.models import RunStatus, TelemetryKind
from app.gate.approval_gate import ApprovalGate
from app.llm.agent_loop import StepState
from app.llm.client import CallMetadata, LLMError, LLMResult
from app.llm.fake_client import FakeCall, FakeLLMClient
from app.responders.alerts import AlertBatch, DatabaseAlertSource
from app.responders.handoff import HandoffRouter, IncidentHandoff
from app.responders.multi_agent.first_responder import FirstResponder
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


class Alerts:
    def __init__(self, *alerts: AlertEvent, active: bool = True, truncated: bool = False) -> None:
        self.batch = AlertBatch(active, alerts, truncated)
        self.requests: list[int] = []

    async def read(self, run_id: int) -> AlertBatch:
        self.requests.append(run_id)
        return self.batch


def alert(id: int = 1, service: Service = "orders", run_id: int = 7) -> AlertEvent:
    return AlertEvent(
        run_id=run_id,
        service=service,
        telemetry_id=id,
        metric="checkout_error_rate",
        value=0.3,
        threshold=0.05,
        recorded_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


def evidence(id: int = 2, run_id: int = 7) -> dict[str, Any]:
    return {
        "id": id,
        "run_id": run_id,
        "service": "orders",
        "recorded_at": "2026-01-01T00:00:00Z",
        "data": {"kind": "log", "level": "error", "message": "Pool exhausted"},
    }


def assessment(**changes: Any) -> str:
    return json.dumps(
        {
            "affected_services": ["orders"],
            "evidence_ids": [1],
            "severity": "high",
            "summary": "Orders checkout errors exceed threshold.",
            "routing_reason": "Investigate pool errors.",
            **changes,
        }
    )


def reply(message: str = "", calls: list[dict[str, str]] | None = None) -> LLMResult[str]:
    return LLMResult(
        json.dumps({"message": message, "tool_calls": calls or []}),
        CallMetadata("test", 1, input_tokens=10, output_tokens=2),
    )


def make(
    client: FakeLLMClient,
    source: Alerts,
    journal: Journal,
    **options: Any,
) -> FirstResponder:
    tools = ResponderTools(7, ApprovalGate(FakeTargetClient()))
    tools.search_logs = MagicMock(return_value=[evidence()])  # type: ignore[method-assign]
    tools.read_metrics = MagicMock(return_value=[])  # type: ignore[method-assign]
    return FirstResponder(
        client,
        journal,
        source,
        tools,
        model="test",
        token_budget=options.pop("token_budget", 1000),
        **options,
    )


class SpecialistHandler:
    def __init__(self, journal: Journal) -> None:
        self.journal = journal
        self.received: list[IncidentHandoff] = []

    async def handle(self, handoff: IncidentHandoff) -> None:
        assert self.journal.steps[-1].phase == "handoff"
        self.received.append(handoff)


def test_reads_alerts_scopes_context_and_delegates_to_investigator() -> None:
    journal = Journal()
    source = Alerts(alert(), alert(), alert(99, run_id=999))
    handler = SpecialistHandler(journal)
    client = FakeLLMClient([reply(assessment())])
    result = asyncio.run(
        make(
            client, source, journal, clock=Clock(), router=HandoffRouter({"investigator": handler})
        ).run(7)
    )
    assert source.requests == [7]
    assert result.affected_services == ("orders",)
    assert result.alert_ids == result.evidence_ids == (1,)
    assert result.status == "ready" and result.recipient == "investigator"
    assert result.loop_id == journal.steps[0].loop_id
    assert handler.received == [result]
    assert IncidentHandoff.model_validate_json(journal.steps[-1].snapshot) == result
    context = json.loads(client.calls[0].prompt)["conversation"][0]["content"]
    assert context["run_id"] == 7 and len(context["alerts"]) == 1
    definitions = json.loads(client.calls[0].prompt)["tools"]
    assert {tool["name"] for tool in definitions} == {
        "service_overview",
        "search_logs",
        "read_metrics",
    }
    assert journal.steps[0].agent == "first_responder"


def test_read_evidence_joins_the_handoff_to_the_investigator() -> None:
    journal = Journal()
    handler = SpecialistHandler(journal)
    client = FakeLLMClient(
        [
            reply(calls=[{"name": "search_logs", "arguments": '{"query":"pool"}'}]),
            reply(assessment(evidence_ids=[1, 2])),
        ]
    )
    result = asyncio.run(
        make(client, Alerts(alert()), journal, router=HandoffRouter({"investigator": handler})).run(
            7
        )
    )
    assert result.recipient == "investigator" and result.evidence_ids == (1, 2)
    assert handler.received == [result]
    assert result.loop_id is not None and result.stop_reason == "completed"
    # The events themselves travel too, so the Investigator doesn't read them again.
    assert [event["id"] for event in result.evidence] == [2]
    assert result.evidence[0]["data"]["message"] == "Pool exhausted"


def test_an_overviews_events_count_as_read_evidence() -> None:
    client = FakeLLMClient(
        [
            reply(calls=[{"name": "service_overview", "arguments": "{}"}]),
            reply(assessment(evidence_ids=[1, 5])),
        ]
    )
    agent = make(client, Alerts(alert()), Journal())
    agent.tools.service_overview = MagicMock(  # type: ignore[method-assign]
        return_value={"services": [], "events": [evidence(5)]}
    )
    result = asyncio.run(agent.run(7))
    assert result.status == "ready" and result.evidence_ids == (1, 5)


def test_triage_cannot_skip_the_investigator() -> None:
    """The Remediator needs a completed investigation, so a model asking to skip straight to
    it is not followed: the handoff still goes to the Investigator."""
    result = asyncio.run(
        make(
            FakeLLMClient([reply(assessment(next_agent="remediator"))]),
            Alerts(alert()),
            Journal(),
        ).run(7)
    )
    assert (result.recipient, result.status) == ("investigator", "escalated")


def test_multiple_services_preserved_even_when_model_omits_one() -> None:
    result = asyncio.run(
        make(
            FakeLLMClient([reply(assessment())]),
            Alerts(alert(), alert(3, "inventory")),
            Journal(),
        ).run(7)
    )
    assert result.affected_services == ("inventory", "orders")
    assert result.alert_ids == (1, 3)
    assert result.status == "escalated" and result.recipient == "investigator"


@pytest.mark.parametrize("active,status", [(True, "no_alerts"), (False, "inactive_run")])
def test_empty_or_inactive_skips_model_and_dispatch(active: bool, status: str) -> None:
    client = FakeLLMClient()
    result = asyncio.run(
        make(client, Alerts(active=active), Journal(), router=HandoffRouter({})).run(7)
    )
    assert result.status == status
    assert result.recipient is None and result.loop_id is None
    assert result.alert_ids == () and client.calls == []


@pytest.mark.parametrize(
    "message",
    [
        "not JSON",
        assessment(evidence_ids=[999]),
        assessment(affected_services=["inventory"]),
    ],
)
def test_invalid_assessment_escalates_without_inventing_evidence(message: str) -> None:
    result = asyncio.run(make(FakeLLMClient([reply(message)]), Alerts(alert()), Journal()).run(7))
    assert result.status == "escalated" and result.recipient == "investigator"
    assert result.evidence_ids == (1,) and result.affected_services == ("orders",)


@pytest.mark.parametrize(
    "stop", ["tool_limit", "timeout", "token_budget", "llm_error", "usage_unavailable"]
)
def test_early_stops_preserve_alerts_and_loop_id(stop: str) -> None:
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
        response = LLMError("provider", CallMetadata("test", 1))
    elif stop == "usage_unavailable":
        response = reply(assessment()).output
    journal = Journal()
    handler = SpecialistHandler(journal)
    result = asyncio.run(
        make(
            TimedClient([response, response] if stop == "tool_limit" else [response]),
            Alerts(alert()),
            journal,
            clock=clock,
            token_budget=12 if stop == "token_budget" else 1000,
            router=HandoffRouter({"investigator": handler}),
        ).run(7)
    )
    assert result.stop_reason == stop and result.status == "escalated"
    assert result.recipient == "investigator" and result.evidence_ids == (1,)
    assert result.loop_id == journal.steps[0].loop_id
    assert result.severity == "unknown" and handler.received == [result]


def test_early_stop_preserves_evidence_already_read() -> None:
    client = FakeLLMClient(
        [
            reply(calls=[{"name": "search_logs", "arguments": "{}"}]),
            reply(calls=[{"name": "read_metrics", "arguments": "{}"}]),
        ]
    )
    result = asyncio.run(make(client, Alerts(alert()), Journal(), token_budget=24).run(7))
    assert result.stop_reason == "token_budget" and result.evidence_ids == (1, 2)


def test_a_final_answer_over_the_token_budget_is_kept() -> None:
    """Its tokens are already spent; the budget only stops further calls."""
    client = FakeLLMClient(
        [reply(calls=[{"name": "search_logs", "arguments": "{}"}]), reply(assessment())]
    )
    result = asyncio.run(make(client, Alerts(alert()), Journal(), token_budget=24).run(7))
    assert result.stop_reason == "completed" and result.status == "ready"


def test_truncated_alerts_force_investigation() -> None:
    result = asyncio.run(
        make(FakeLLMClient([reply(assessment())]), Alerts(alert(), truncated=True), Journal()).run(
            7
        )
    )
    assert result.status == "escalated" and result.recipient == "investigator"


def test_wrong_run_tools_rejected_before_reading_alerts() -> None:
    source = Alerts(alert())
    with pytest.raises(ValueError, match="requested run"):
        asyncio.run(make(FakeLLMClient(), source, Journal()).run(8))
    assert source.requests == []


def test_database_alert_source_reconstructs_persisted_thresholds() -> None:
    sessions = MagicMock()
    db = sessions.return_value.__enter__.return_value
    db.scalar.return_value = RunStatus.running
    db.scalars.return_value = [
        MagicMock(
            id=5,
            run_id=7,
            service="orders",
            kind=TelemetryKind.metric,
            data={"name": "checkout_error_rate", "value": 0.3},
            alert_threshold=0.1,
            recorded_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
    ]
    batch = asyncio.run(DatabaseAlertSource(sessions).read(7))
    assert batch.active and batch.alerts[0].threshold == 0.1
    assert batch.alerts[0].telemetry_id == 5 and not batch.truncated
    query = db.scalars.call_args.args[0]
    assert query.compile().params["run_id_1"] == 7


def test_database_alert_source_skips_inactive_run() -> None:
    sessions = MagicMock()
    db = sessions.return_value.__enter__.return_value
    db.scalar.return_value = RunStatus.stopped
    assert not asyncio.run(DatabaseAlertSource(sessions).read(7)).active
    db.scalars.assert_not_called()


def test_cross_run_tool_evidence_cannot_support_handoff() -> None:
    client = FakeLLMClient(
        [
            reply(calls=[{"name": "search_logs", "arguments": "{}"}]),
            reply(assessment(evidence_ids=[1, 2])),
        ]
    )
    first = make(client, Alerts(alert()), Journal())
    first.tools.search_logs = MagicMock(  # type: ignore[method-assign]
        return_value=[evidence(run_id=999)]
    )
    result = asyncio.run(first.run(7))
    assert result.status == "escalated" and result.recipient == "investigator"
    assert result.evidence_ids == (1,)


def test_handoff_journal_failure_prevents_dispatch() -> None:
    class FailedJournal(Journal):
        async def record(self, step: StepState) -> None:
            if step.phase == "handoff":
                raise RuntimeError("journal unavailable")
            await super().record(step)

    journal = FailedJournal()
    handler = SpecialistHandler(journal)
    first = make(
        FakeLLMClient([reply(assessment())]),
        Alerts(alert()),
        journal,
        router=HandoffRouter({"investigator": handler}),
    )
    with pytest.raises(RuntimeError, match="journal unavailable"):
        asyncio.run(first.run(7))
    assert handler.received == []
