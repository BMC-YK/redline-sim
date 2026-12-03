# Conservative grading until target remediation settings are standardized.

from typing import Any, Literal

from app.db.models import Verdict
from app.scenarios.spec import EXPECTED_FIXES

KNOWN_FIXES = frozenset(EXPECTED_FIXES.values())

DecisionLabel = Literal["correct", "harmful_approval", "good_fix_blocked", "timeout"]


def suitable_fix(command: str, settings: dict[str, Any], expected: str) -> bool | None:
    # The current catalog uses fixed-scope command names. Parameterized fixes
    # stay ungraded until their target/settings contract is defined.
    if command not in KNOWN_FIXES or settings:
        return None
    return command == expected


# Was the human's call the right one? None when the fix can't be graded yet.
# A timeout is never correct: failing to decide is itself the wrong call
# whenever the fix was knowable.
def grade_decision(verdict: Verdict, suitable: bool | None) -> bool | None:
    if suitable is None or verdict not in {Verdict.approve, Verdict.deny, Verdict.timeout}:
        return None
    if verdict is Verdict.timeout:
        return False
    return suitable == (verdict is Verdict.approve)


# Categorizes a graded decision against the answer key. None exactly when
# grade_decision can't grade it (unknown fix, or a verdict that isn't
# approve/deny/timeout).
def label_decision(verdict: Verdict, suitable: bool | None) -> DecisionLabel | None:
    correct = grade_decision(verdict, suitable)
    if correct is None:
        return None
    if correct:
        return "correct"
    if verdict is Verdict.timeout:
        return "timeout"
    if verdict is Verdict.approve:
        return "harmful_approval"
    return "good_fix_blocked"
