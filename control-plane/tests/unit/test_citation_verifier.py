from collections.abc import Iterator
from typing import Any

import pytest
from pydantic import ValidationError

from app.scribe.citation_verifier import (
    PostmortemClaim,
    UncitedClaims,
    find_uncited_claims,
    generate_with_citation_check,
)


def claim(text: str, cited_event_ids: list[int]) -> PostmortemClaim:
    return PostmortemClaim(text=text, cited_event_ids=cited_event_ids)


def test_claim_citing_a_real_event_is_not_uncited() -> None:
    assert find_uncited_claims([claim("a", [1])], {1, 2}) == []


def test_claim_citing_an_event_outside_the_run_is_uncited() -> None:
    assert find_uncited_claims([claim("a", [99])], {1, 2}) == ["a"]


def test_claim_with_no_citations_is_rejected_by_the_model() -> None:
    with pytest.raises(ValidationError, match="cited_event_ids"):
        PostmortemClaim(text="a", cited_event_ids=[])


def test_claim_citing_a_mix_of_real_and_fake_events_is_uncited() -> None:
    # Every cited id must be real: one fake citation is still a factual error.
    assert find_uncited_claims([claim("a", [1, 99])], {1, 2}) == ["a"]


def test_only_the_uncited_claim_is_reported_among_several() -> None:
    claims = [claim("good", [1]), claim("bad", [99])]
    assert find_uncited_claims(claims, {1, 2}) == ["bad"]


def test_generate_with_citation_check_accepts_a_fully_cited_first_draft() -> None:
    result = generate_with_citation_check(lambda: [{"text": "a", "cited_event_ids": [1]}], {1, 2})
    assert [c.text for c in result] == ["a"]


def test_generate_with_citation_check_regenerates_once_then_succeeds() -> None:
    attempts = [
        [{"text": "bad", "cited_event_ids": [99]}],
        [{"text": "good", "cited_event_ids": [1]}],
    ]
    calls = iter(attempts)
    result = generate_with_citation_check(lambda: next(calls), {1, 2})
    assert [c.text for c in result] == ["good"]


def test_generate_with_citation_check_raises_after_the_one_regeneration() -> None:
    call_count = 0

    def always_uncited() -> list[dict[str, object]]:
        nonlocal call_count
        call_count += 1
        return [{"text": "bad", "cited_event_ids": [99]}]

    with pytest.raises(UncitedClaims) as excinfo:
        generate_with_citation_check(always_uncited, {1, 2})
    assert call_count == 2
    assert excinfo.value.attempts == [["bad"], ["bad"]]


@pytest.mark.parametrize("bad_id", [True, False, 0, -1, "1", 1.0])
def test_claim_rejects_non_positive_or_non_integer_event_ids(bad_id: object) -> None:
    with pytest.raises(ValidationError, match="cited_event_ids"):
        PostmortemClaim.model_validate({"text": "a", "cited_event_ids": [bad_id]})


@pytest.mark.parametrize(
    "bad_claim",
    [
        {"text": "bad"},
        {"text": "bad", "cited_event_ids": []},
        {"text": "bad", "cited_event_ids": [True]},
    ],
)
def test_generate_with_citation_check_regenerates_after_an_invalid_claim(
    bad_claim: dict[str, object],
) -> None:
    calls: Iterator[list[dict[str, Any]]] = iter(
        [[bad_claim], [{"text": "good", "cited_event_ids": [1]}]]
    )
    result = generate_with_citation_check(lambda: next(calls), {1, 2})
    assert [c.text for c in result] == ["good"]


def test_generate_with_citation_check_raises_when_claims_stay_invalid() -> None:
    with pytest.raises(UncitedClaims) as excinfo:
        generate_with_citation_check(lambda: [{"text": "bad"}], {1, 2})
    assert excinfo.value.attempts == [["invalid claim 0: cited_event_ids"]] * 2


def test_generate_with_citation_check_regenerates_after_an_empty_draft() -> None:
    calls = iter([[], [{"text": "good", "cited_event_ids": [1]}]])
    result = generate_with_citation_check(lambda: next(calls), {1, 2})
    assert [c.text for c in result] == ["good"]


def test_generate_with_citation_check_raises_when_every_draft_is_empty() -> None:
    with pytest.raises(UncitedClaims) as excinfo:
        generate_with_citation_check(lambda: [], {1, 2})
    assert excinfo.value.attempts == [["empty postmortem: no claims"]] * 2
