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
    assert markdown.startswith("## What Happened\n")  # the Debrief already shows the title
    assert "- Checkout slowed down. [#11]" in markdown
    assert "- Inventory was slow. [#11]" in markdown  # the root cause joins What Happened
    assert "1. Orders timed out calling inventory. [#11]" in markdown  # duplicate id once
    assert "2. Latency recovered. [#12]" in markdown
    assert "Correct fix" not in markdown  # shown by the Debrief's Answer Key


def test_decoys_are_one_line_each_in_the_response_with_no_internal_names() -> None:
    markdown = render_markdown(evidence(), draft())
    response = markdown.split("## How the Response Went", 1)[1].split("## Lessons", 1)[0]
    assert "- **Innocent Deploy:** A storefront deploy happened. [#13]" in response
    assert "d2_innocent_deploy" not in markdown
    assert "It was unrelated." not in markdown  # the Debrief explains each decoy


def test_internal_names_the_model_writes_read_as_plain_words() -> None:
    leaky = Claim(
        text="The d1_noisy_warnings looked bad, but `rollback_deployment` fixed it.",
        cited_event_ids=[11],
    )
    markdown = render_markdown(
        evidence(),
        draft(response=[leaky], follow_ups=["Try disable_leak_and_restart sooner."]),
    )
    assert "The Noisy Warnings looked bad, but Rollback Deployment fixed it. [#11]" in markdown
    assert "- Try Disable Leak and Restart sooner." in markdown
    for name in ("d1_noisy_warnings", "rollback_deployment", "disable_leak_and_restart"):
        assert name not in markdown


def test_sections_are_capped_so_the_postmortem_stays_short() -> None:
    many = [Claim(text=f"Moment {n}.", cited_event_ids=[11]) for n in range(1, 9)]
    markdown = render_markdown(
        evidence(), draft(timeline=many, response=many, follow_ups=["One.", "Two.", "Three."])
    )
    assert "5. Moment 5." in markdown and "6. Moment 6." not in markdown
    response = markdown.split("## How the Response Went", 1)[1].split("## Lessons", 1)[0]
    assert "Moment 3." in response and "Moment 4." not in response
    assert markdown.endswith("## Lessons\n\n- One.\n- Two.\n")


def test_a_decoy_without_notes_adds_nothing_and_made_up_decoys_are_ignored() -> None:
    assert "Innocent Deploy" not in render_markdown(evidence(), draft(decoys=[]))
    note = DecoyNote(kind="d9_made_up", claims=[Claim(text="Invented.", cited_event_ids=[11])])
    markdown = render_markdown(evidence(decoys=[]), draft(decoys=[note]))
    assert "Invented." not in markdown


def test_blank_lessons_are_dropped() -> None:
    markdown = render_markdown(evidence(), draft())
    assert markdown.endswith("## Lessons\n\n- Check dependencies before rolling back.\n")
    assert render_markdown(evidence(), draft(follow_ups=[])).endswith(
        "_Nothing the evidence supports._\n"
    )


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
    result, metadata = asyncio.run(scribe.draft(evidence()))
    assert result == draft() and metadata.model == "test-model"
    [call] = llm.calls
    assert call.model == "test-model" and call.schema is PostmortemDraft
    assert call.instructions is not None and "cited_event_ids" in call.instructions
    sent = json.loads(call.prompt)
    assert sent["problems_with_your_last_draft"] == []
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
