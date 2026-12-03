# Plain rule checks that a generated scenario spec must pass before use.
#
# Every rule a generated spec must follow is already encoded in
# app.scenarios.spec.ScenarioDefinition (allowed fault/decoy kinds, their settings
# ranges, and the answer-key consistency rules). This module adds the reject-and-retry
# loop around that schema: a generated spec that fails any rule is rejected, the
# generator gets another attempt, and SpecRejected is raised once attempts run out.

from collections.abc import Callable
from typing import Any

from pydantic import ValidationError
from pydantic_core import ErrorDetails

from app.scenarios.spec import ScenarioDefinition

MAX_ATTEMPTS = 3


# Raised when every generation attempt for a spec failed validation.
class SpecRejected(Exception):
    def __init__(self, attempts: list[list[str]]) -> None:
        self.attempts = attempts
        reasons = "; ".join(reason for attempt in attempts for reason in attempt)
        super().__init__(f"spec rejected after {len(attempts)} attempt(s): {reasons}")


# Check one generated spec against every rule of what the director may produce.
# Raises pydantic.ValidationError, naming every failing rule, if the spec is invalid.
def validate_spec(raw: dict[str, Any]) -> ScenarioDefinition:
    return ScenarioDefinition.model_validate(raw)


# Call `generate` up to `max_attempts` times, validating each result. Returns the
# first spec that passes every rule. Raises SpecRejected, carrying every attempt's
# failure reasons, once `max_attempts` is exhausted.
def generate_with_retries(
    generate: Callable[[], dict[str, Any]], *, max_attempts: int = MAX_ATTEMPTS
) -> ScenarioDefinition:
    attempts: list[list[str]] = []
    for _ in range(max_attempts):
        raw = generate()
        try:
            return validate_spec(raw)
        except ValidationError as exc:
            attempts.append([_describe(error) for error in exc.errors()])
    raise SpecRejected(attempts)


def _describe(error: ErrorDetails) -> str:
    loc = ".".join(str(part) for part in error["loc"])
    return f"{loc}: {error['msg']}" if loc else str(error["msg"])
