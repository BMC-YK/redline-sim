import asyncio
import json
from datetime import UTC, datetime
from typing import Any

from app.llm.client import strict_format
from app.llm.fake_client import FakeLLMClient
from app.scenarios.spec import AnswerKey
from app.scribe.scribe import (
    Claim,
    DecoyNote,
    Evidence,
    PostmortemDraft,
    Scribe,
    citation_problems,
    render_markdown,
)


def evidence(decoys: list[dict[str, Any]] | None = None) -> Evidence:
    decoys = (
        [{"kind": "d2_innocent_deploy", "service": "storefront", "version": "v2"}]
        if decoys is None
        else decoys
    )
    return Evidence(
        run_id=7,
        title="Checkout latency",
        alert_text="Checkout is slow.",
        responder="single",
        mode="training",
        status="recovered",
        started_at=datetime(2026, 12, 1, 10, 0, tzinfo=UTC),
        ended_at=datetime(2026, 12, 1, 10, 5, tzinfo=UTC),
        answer_key=AnswerKey(
            true_cause="Inventory answers slowly.",
            correct_fix="enable_orders_timeout_fallback",
            decoy_explanations={d["kind"]: "It was unrelated." for d in decoys},
        ),
        decoys=decoys,
        events=[
            {"id": 11, "kind": "log", "level": "error", "message": "timeout calling inventory"}
        ],
        actions=[],
        steps=[],
        score={"recovered": True},
        event_ids={11},
    )


def draft(**overrides: Any) -> PostmortemDraft:
    values: dict[str, Any] = {
        "summary": [Claim(text="Checkout slowed down.", cited_event_ids=[11])],
        "timeline": [
            Claim(text="Orders timed out calling inventory.", cited_event_ids=[11, 11]),
            Claim(text="Latency recovered.", cited_event_ids=[12]),
        ],
        "root_cause": [Claim(text="Inventory was slow.", cited_event_ids=[11])],
        "response": [],
        "decoys": [
            DecoyNote(
                kind="d2_innocent_deploy",
                claims=[Claim(text="A storefront deploy happened.", cited_event_ids=[13])],
            )
        ],
        "follow_ups": ["Check dependencies before rolling back.", "  "],
    }
    return PostmortemDraft(**(values | overrides))


def test_draft_schema_is_accepted_by_strict_structured_output() -> None:
    strict_format(PostmortemDraft)


def test_markdown_cites_event_ids_after_each_claim() -> None:
    markdown = render_markdown(evidence(), draft())
    assert markdown.startswith("# Postmortem: Checkout latency\n")
    assert "- Checkout slowed down. [#11]" in markdown
    assert "1. Orders timed out calling inventory. [#11]" in markdown  # duplicate id once
    assert "2. Latency recovered. [#12]" in markdown
    assert "**Correct fix:** `enable_orders_timeout_fallback`" in markdown
    assert "## Response\n\n_No supported findings._" in markdown


def test_decoy_section_has_explanation_and_evidence_for_each_decoy() -> None:
    markdown = render_markdown(evidence(), draft())
    decoys = markdown.split("## Decoys", 1)[1].split("## Follow-ups", 1)[0]
    assert "### Innocent deploy (`d2_innocent_deploy`)" in decoys
    assert "**Why it was a red herring:** It was unrelated." in decoys
    assert "- A storefront deploy happened. [#13]" in decoys


def test_decoy_without_notes_still_gets_a_section() -> None:
    markdown = render_markdown(evidence(), draft(decoys=[]))
    assert "### Innocent deploy (`d2_innocent_deploy`)" in markdown
    assert "_No telemetry from this run shows the decoy._" in markdown


def test_notes_for_decoys_not_in_the_scenario_are_ignored() -> None:
    note = DecoyNote(kind="d9_made_up", claims=[Claim(text="Invented.", cited_event_ids=[11])])
    markdown = render_markdown(evidence(decoys=[]), draft(decoys=[note]))
    assert "This scenario had no decoys." in markdown
    assert "Invented." not in markdown


def test_blank_follow_ups_are_dropped() -> None:
    markdown = render_markdown(evidence(), draft())
    assert markdown.endswith("## Follow-ups\n\n- Check dependencies before rolling back.\n")
    assert render_markdown(evidence(), draft(follow_ups=[])).endswith("_None._\n")


def test_claims_lists_every_claim_that_needs_a_citation() -> None:
    texts = [claim.text for claim in draft().claims()]
    assert texts == [
        "Checkout slowed down.",
        "Orders timed out calling inventory.",
        "Latency recovered.",
        "Inventory was slow.",
        "A storefront deploy happened.",
    ]


def test_draft_sends_the_run_record_and_instructions_to_the_llm() -> None:
    llm = FakeLLMClient([draft().model_dump_json()])
    scribe = Scribe(llm, sessions=None, model="test-model")  # type: ignore[arg-type]
    result = asyncio.run(scribe.draft(evidence()))
    assert result == draft()
    [call] = llm.calls
    assert call.model == "test-model" and call.schema is PostmortemDraft
    assert call.instructions is not None and "cited_event_ids" in call.instructions
    sent = json.loads(call.prompt)
    assert sent["scenario"]["true_cause"] == "Inventory answers slowly."
    assert sent["scenario"]["decoys"] == [
        {"kind": "d2_innocent_deploy", "why_misleading": "It was unrelated."}
    ]
    assert [event["id"] for event in sent["events"]] == [11]


def test_a_fully_cited_draft_has_no_citation_problems() -> None:
    claim = Claim(text="Checkout slowed down.", cited_event_ids=[11])
    good = draft(timeline=[claim], decoys=[DecoyNote(kind="d2_innocent_deploy", claims=[claim])])
    assert citation_problems(good, {11}) == []


def test_uncited_claims_and_unknown_event_ids_are_problems() -> None:
    problems = citation_problems(
        draft(summary=[Claim(text="Checkout slowed down.", cited_event_ids=[])]), {11}
    )
    assert problems == [
        "no citation: 'Checkout slowed down.'",
        "unknown event ids [12]: 'Latency recovered.'",
        "unknown event ids [13]: 'A storefront deploy happened.'",
    ]
