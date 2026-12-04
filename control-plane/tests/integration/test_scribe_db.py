"""The Scribe against a real Postgres. Needs RUNNER_TEST_DATABASE_URL; skipped otherwise."""

import asyncio
import json
import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema

from app.db.models import (
    Action,
    ActionOrigin,
    ActionRisk,
    ActionStatus,
    ApprovalPolicy,
    Base,
    Decision,
    Postmortem,
    Responder,
    Run,
    RunMode,
    RunStatus,
    Telemetry,
    TelemetryKind,
    User,
    Verdict,
)
from app.llm.client import CallMetadata, LLMResult
from app.llm.fake_client import FakeLLMClient
from app.scenarios.curated import import_curated
from app.scribe.scribe import (
    MAX_EVENTS,
    Claim,
    DecoyNote,
    InvalidCitations,
    PostmortemDraft,
    RunNotFinished,
    Scribe,
    gather_evidence,
)

START = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)


@pytest.fixture
def sessions() -> Iterator[sessionmaker[Session]]:
    url = os.environ.get("RUNNER_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set RUNNER_TEST_DATABASE_URL for PostgreSQL integration tests.")
    schema = f"scribe_{uuid4().hex}"
    admin = create_engine(url)
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    try:
        with admin.begin() as connection:
            connection.execute(CreateSchema(schema))
        Base.metadata.create_all(engine)
        factory = sessionmaker(engine, expire_on_commit=False)
        with factory.begin() as db:
            db.add(User(id="owner", email="owner@example.invalid"))
        yield factory
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.execute(DropSchema(schema, cascade=True, if_exists=True))
        admin.dispose()


def make_run(sessions: sessionmaker[Session], status: RunStatus = RunStatus.recovered) -> int:
    with sessions() as db:
        spec_id = import_curated(db)["checkout-latency-v1"]  # F4 with D2 and D3 decoys
    with sessions.begin() as db:
        run = Run(
            spec_id=spec_id,
            created_by="owner",
            responder=Responder.single,
            mode=RunMode.training,
            approval_policy=ApprovalPolicy.manual,
            status=status,
            seed=0,
        )
        db.add(run)
        db.flush()
        return run.id


def add_log(db: Session, run_id: int, level: str, message: str, seconds: int) -> int:
    row = Telemetry(
        run_id=run_id,
        service="orders",
        kind=TelemetryKind.log,
        data={"level": level, "message": message},
        recorded_at=START + timedelta(seconds=seconds),
    )
    db.add(row)
    db.flush()
    return row.id


def add_metric(
    db: Session, run_id: int, value: float, seconds: int, threshold: float | None = None
) -> int:
    row = Telemetry(
        run_id=run_id,
        service="storefront",
        kind=TelemetryKind.metric,
        data={"name": "checkout_p95_latency_ms", "value": value},
        alert_threshold=threshold,
        recorded_at=START + timedelta(seconds=seconds),
    )
    db.add(row)
    db.flush()
    return row.id


def reply(event_id: int) -> str:
    claim = Claim(text="Checkout slowed down.", cited_event_ids=[event_id])
    return PostmortemDraft(
        summary=[claim],
        timeline=[claim],
        root_cause=[claim],
        response=[],
        decoys=[DecoyNote(kind="d2_innocent_deploy", claims=[])],
        follow_ups=["Look at dependencies first."],
    ).model_dump_json()


def test_evidence_keeps_notable_events_and_collapses_repeated_log_lines(
    sessions: sessionmaker[Session],
) -> None:
    run_id = make_run(sessions)
    with sessions.begin() as db:
        first = add_log(db, run_id, "error", "timeout calling inventory", 1)
        add_log(db, run_id, "error", "timeout calling inventory", 2)
        add_log(db, run_id, "error", "timeout calling inventory", 3)
        add_log(db, run_id, "info", "order accepted", 4)
        warning = add_log(db, run_id, "warning", "slow response on /catalog", 5)
        add_metric(db, run_id, 300, 6)  # under the threshold: not evidence
        alert = add_metric(db, run_id, 2400, 7, threshold=1000)
        cited = add_log(db, run_id, "info", "deploy: storefront version catalog-labels-v2", 8)
        action = Action(
            run_id=run_id,
            command="rollback_deployment",
            settings={"service": "storefront"},
            origin=ActionOrigin.agent,
            risk=ActionRisk.high,
            reasoning="A deploy happened right before.",
            cited_event_ids=[cited],
            status=ActionStatus.denied,
        )
        db.add(action)
        db.flush()
        db.add(
            Decision(
                action_id=action.id,
                run_id=run_id,
                created_by="owner",
                verdict=Verdict.deny,
                reason="Deploy is unrelated.",
                shown_at=START,
                decided_at=START,
            )
        )

    with sessions() as db:
        evidence = gather_evidence(db, run_id)

    assert [event["id"] for event in evidence.events] == [first, warning, alert, cited]
    assert evidence.event_ids == {first, warning, alert, cited}
    repeated = evidence.events[0]
    assert repeated["repeats"] == 3
    assert repeated["last_seen"] == (START + timedelta(seconds=3)).isoformat()
    assert evidence.events[2] | {"at": None} == {
        "id": alert,
        "at": None,
        "service": "storefront",
        "kind": "alert",
        "metric": "checkout_p95_latency_ms",
        "value": 2400,
        "threshold": 1000,
    }
    [proposed] = evidence.actions
    assert proposed["status"] == "denied"
    assert proposed["decision"] == {
        "verdict": "deny",
        "reason": "Deploy is unrelated.",
        "by_human": True,
    }
    assert [d["kind"] for d in evidence.decoys] == ["d2_innocent_deploy", "d3_slow_side_endpoint"]


def test_evidence_is_capped_keeping_cited_events(sessions: sessionmaker[Session]) -> None:
    run_id = make_run(sessions)
    with sessions.begin() as db:
        ids = [add_log(db, run_id, "warning", f"warning {i}", i) for i in range(MAX_EVENTS + 20)]
        db.add(
            Action(
                run_id=run_id,
                command="restart_redis",
                origin=ActionOrigin.agent,
                risk=ActionRisk.high,
                cited_event_ids=[ids[-1]],
            )
        )
    with sessions() as db:
        events = gather_evidence(db, run_id).events
    assert len(events) == MAX_EVENTS
    assert ids[-1] in {event["id"] for event in events}
    assert [event["id"] for event in events] == sorted(event["id"] for event in events)


def test_scribe_saves_postmortem_once_and_cites_events(sessions: sessionmaker[Session]) -> None:
    run_id = make_run(sessions)
    with sessions.begin() as db:
        event_id = add_log(db, run_id, "error", "timeout calling inventory", 1)
    usage = CallMetadata("test-model", 1, None, 1200, None, 400, Decimal("0.0007"))
    llm = FakeLLMClient([LLMResult(reply(event_id), usage)])
    scribe = Scribe(llm, sessions, model="test-model")

    postmortem_id = asyncio.run(scribe.write(run_id))
    assert asyncio.run(scribe.write(run_id)) == postmortem_id  # no second LLM call
    assert len(llm.calls) == 1
    assert [e["id"] for e in json.loads(llm.calls[0].prompt)["events"]] == [event_id]

    with sessions() as db:
        postmortem = db.get(Postmortem, postmortem_id)
        assert postmortem is not None and postmortem.run_id == run_id
        markdown = postmortem.markdown
        # US-08: what writing it cost.
        assert (postmortem.model, postmortem.input_tokens, postmortem.output_tokens) == (
            "test-model",
            1200,
            400,
        )
        assert postmortem.cost_usd == Decimal("0.0007")
        assert db.scalar(select(func.count()).select_from(Postmortem)) == 1
    assert f"- Checkout slowed down. [#{event_id}]" in markdown
    # A short recap: the Debrief shows the decoys' explanations, and internal names never show.
    assert markdown.startswith("## What Happened")
    for name in ("d2_innocent_deploy", "d3_slow_side_endpoint", "Postmortem:", "Correct fix"):
        assert name not in markdown


def test_scribe_does_not_save_a_draft_citing_events_it_was_not_given(
    sessions: sessionmaker[Session],
) -> None:
    run_id = make_run(sessions)
    with sessions.begin() as db:
        event_id = add_log(db, run_id, "error", "timeout calling inventory", 1)
    llm = FakeLLMClient([reply(event_id + 1000), reply(event_id + 2000)])
    with pytest.raises(InvalidCitations):
        asyncio.run(Scribe(llm, sessions, model="test-model").write(run_id))
    assert len(llm.calls) == 2  # FR-12: one regeneration, then it gives up
    with sessions() as db:
        assert db.scalar(select(func.count()).select_from(Postmortem)) == 0


def test_scribe_regenerates_once_told_what_was_wrong(sessions: sessionmaker[Session]) -> None:
    run_id = make_run(sessions)
    with sessions.begin() as db:
        event_id = add_log(db, run_id, "error", "timeout calling inventory", 1)
    llm = FakeLLMClient([reply(event_id + 1000), reply(event_id)])
    postmortem_id = asyncio.run(Scribe(llm, sessions, model="test-model").write(run_id))
    retry = json.loads(llm.calls[1].prompt)["problems_with_your_last_draft"]
    assert retry and all("unknown event ids" in problem for problem in retry)
    with sessions() as db:
        postmortem = db.get(Postmortem, postmortem_id)
        assert postmortem is not None and f"[#{event_id}]" in postmortem.markdown


def test_scribe_refuses_a_run_that_is_still_going(sessions: sessionmaker[Session]) -> None:
    run_id = make_run(sessions, RunStatus.running)
    llm = FakeLLMClient()
    with pytest.raises(RunNotFinished):
        asyncio.run(Scribe(llm, sessions, model="test-model").write(run_id))
    assert llm.calls == []
