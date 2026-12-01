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
