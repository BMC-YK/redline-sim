"""Conservative grading until target remediation settings are standardized."""

from typing import Any

from app.db.models import Verdict
from app.scenarios.spec import EXPECTED_FIXES

KNOWN_FIXES = frozenset(EXPECTED_FIXES.values())


def suitable_fix(command: str, settings: dict[str, Any], expected: str) -> bool | None:
    # The current catalog uses fixed-scope command names. Parameterized fixes
    # stay ungraded until their target/settings contract is defined.
    if command not in KNOWN_FIXES or settings:
        return None
    return command == expected


def grade_decision(verdict: Verdict, suitable: bool | None) -> bool | None:
    if suitable is None or verdict not in {Verdict.approve, Verdict.deny}:
        return None
    return suitable == (verdict is Verdict.approve)
