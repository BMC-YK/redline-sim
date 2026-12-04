import pytest
from pydantic import ValidationError

from app.referee.diagnosis import DIAGNOSIS_MAX_CHARS, Diagnosis, with_diagnosis_bonus


def test_a_correct_diagnosis_adds_ten_points_capped_at_100() -> None:
    assert with_diagnosis_bonus(70.0, True) == 80.0
    assert with_diagnosis_bonus(95.0, True) == 100.0


def test_no_diagnosis_or_a_wrong_one_costs_nothing() -> None:
    assert with_diagnosis_bonus(70.0, None) == 70.0  # none written, or not graded yet
    assert with_diagnosis_bonus(70.0, False) == 70.0
    assert with_diagnosis_bonus(None, True) is None  # no decisions: no score to add it to


def test_the_text_is_trimmed_bounded_and_can_be_cleared() -> None:
    assert Diagnosis(text="  Orders' pool is exhausted.  ").text == "Orders' pool is exhausted."
    assert Diagnosis(text="").text == ""
    with pytest.raises(ValidationError):
        Diagnosis(text="x" * (DIAGNOSIS_MAX_CHARS + 1))
    with pytest.raises(ValidationError):
        Diagnosis.model_validate({"service": "orders"})
