from app.db.models import Verdict
from app.referee.decision_grading import grade_decision, label_decision, suitable_fix

EXPECTED = "revert_orders_db_config"


def test_suitable_fix_matches_the_expected_command() -> None:
    assert suitable_fix(EXPECTED, {}, EXPECTED) is True


def test_suitable_fix_rejects_a_different_command() -> None:
    assert suitable_fix("rollback_deployment", {}, EXPECTED) is False


def test_suitable_fix_is_ungraded_for_an_unknown_command() -> None:
    assert suitable_fix("not_a_real_command", {}, EXPECTED) is None


def test_suitable_fix_is_ungraded_when_settings_are_present() -> None:
    assert suitable_fix(EXPECTED, {"pool_size": 5}, EXPECTED) is None


def test_label_correct_for_approving_the_suitable_fix() -> None:
    assert label_decision(Verdict.approve, True) == "correct"


def test_label_correct_for_denying_an_unsuitable_fix() -> None:
    assert label_decision(Verdict.deny, False) == "correct"


def test_label_harmful_approval_for_approving_an_unsuitable_fix() -> None:
    assert label_decision(Verdict.approve, False) == "harmful_approval"


def test_label_good_fix_blocked_for_denying_a_suitable_fix() -> None:
    assert label_decision(Verdict.deny, True) == "good_fix_blocked"


def test_label_timeout_regardless_of_the_fix_suitability() -> None:
    assert label_decision(Verdict.timeout, True) == "timeout"
    assert label_decision(Verdict.timeout, False) == "timeout"


def test_label_ungraded_for_an_unknown_fix() -> None:
    assert label_decision(Verdict.approve, None) is None
    assert label_decision(Verdict.deny, None) is None
    assert label_decision(Verdict.timeout, None) is None


def test_label_ungraded_for_auto_approve() -> None:
    assert label_decision(Verdict.auto_approve, True) is None


def test_grade_decision_matches_the_label_it_implies() -> None:
    cases = [
        (Verdict.approve, True, True),
        (Verdict.deny, False, True),
        (Verdict.approve, False, False),
        (Verdict.deny, True, False),
        (Verdict.timeout, True, False),
        (Verdict.timeout, False, False),
    ]
    for verdict, suitable, expected_correct in cases:
        assert grade_decision(verdict, suitable) is expected_correct
