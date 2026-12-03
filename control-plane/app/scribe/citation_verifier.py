# Checks that every postmortem claim cites a real event (a Telemetry row
# from the run, the same evidence an agent cites via Action.cited_event_ids),
# and regenerates the postmortem once if any claim doesn't.
#
# The Scribe's actual LLM-backed generation is a separate, later concern;
# this module only owns the generate-validate-retry loop and what counts as
# a "real event," so it works today with any generator callable.

from collections.abc import Callable
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Telemetry

MAX_ATTEMPTS = 2  # the first draft, plus one regeneration

# Strict so a stray bool (True) or numeric string isn't coerced into an event id.
EventId = Annotated[int, Field(strict=True, gt=0)]


class PostmortemClaim(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    cited_event_ids: Annotated[list[EventId], Field(min_length=1)]


class UncitedClaims(Exception):
    """Raised when every generation attempt was rejected: empty, malformed, or
    with at least one claim uncited."""

    def __init__(self, attempts: list[list[str]]) -> None:
        self.attempts = attempts
        reasons = "; ".join(text for attempt in attempts for text in attempt)
        super().__init__(f"postmortem rejected after {len(attempts)} attempt(s): {reasons}")


def event_ids_for_run(db: Session, run_id: int) -> set[int]:
    return set(db.scalars(select(Telemetry.id).where(Telemetry.run_id == run_id)))


# Returns each uncited claim's text, or an empty list if every claim cites
# at least one real event and none cite an event outside this run.
def find_uncited_claims(claims: list[PostmortemClaim], valid_event_ids: set[int]) -> list[str]:
    return [claim.text for claim in claims if not set(claim.cited_event_ids) <= valid_event_ids]


def generate_with_citation_check(
    generate: Callable[[], list[dict[str, Any]]],
    valid_event_ids: set[int],
    *,
    max_attempts: int = MAX_ATTEMPTS,
) -> list[PostmortemClaim]:
    attempts: list[list[str]] = []
    for _ in range(max_attempts):
        claims, problems = _parse_draft(generate())
        problems += find_uncited_claims(claims, valid_event_ids)
        if not problems:
            return claims
        attempts.append(problems)
    raise UncitedClaims(attempts)


# Validates each raw claim on its own, so a malformed claim (missing or empty
# cited_event_ids, a non-integer id) is reported and triggers a regeneration
# instead of escaping as a ValidationError. An empty draft is also rejected:
# a postmortem with no claims has nothing cited.
def _parse_draft(raw_claims: list[dict[str, Any]]) -> tuple[list[PostmortemClaim], list[str]]:
    if not raw_claims:
        return [], ["empty postmortem: no claims"]
    claims: list[PostmortemClaim] = []
    problems: list[str] = []
    for index, raw in enumerate(raw_claims):
        try:
            claims.append(PostmortemClaim.model_validate(raw))
        except ValidationError as error:
            fields = ", ".join(
                sorted({str(e["loc"][0]) if e["loc"] else "claim" for e in error.errors()})
            )
            problems.append(f"invalid claim {index}: {fields}")
    return claims, problems
