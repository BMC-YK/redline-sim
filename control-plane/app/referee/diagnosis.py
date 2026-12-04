"""The trainee's root-cause diagnosis (US-21, FR-29): optional free text, and its bonus.

The Live Console has one optional box for it. It's saved as the trainee types, can change until
the run's cleanup begins, and only the Referee and the Debrief ever see it: it is never sent to
the responder agents. A diagnosis is a bonus, never a requirement: none, or a wrong one, costs
nothing. Grading free text needs an LLM, so ``scores.t_diagnosis_correct`` stays unset until
that grader exists (it needs a working OpenAI key); once it sets True, a correct diagnosis adds
``DIAGNOSIS_BONUS`` points to the trainee score, capped at 100.
"""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints

from app.db.models import Run

DIAGNOSIS_MAX_CHARS = 1000
DIAGNOSIS_BONUS = 10.0

DiagnosisText = Annotated[
    str, StringConstraints(strip_whitespace=True, max_length=DIAGNOSIS_MAX_CHARS)
]


class Diagnosis(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # An empty text clears the diagnosis.
    text: DiagnosisText


def saved_diagnosis(run: Run) -> str | None:
    """The diagnosis stored on a run, if the trainee wrote one."""
    return run.trainee_diagnosis or None


def with_diagnosis_bonus(trainee_score: float | None, correct: bool | None) -> float | None:
    """The trainee score with the diagnosis bonus: only ever added, never taken away. With no
    decisions to score there is no trainee score, so there's nothing to add the bonus to."""
    if trainee_score is None or correct is not True:
        return trainee_score
    return min(100.0, trainee_score + DIAGNOSIS_BONUS)
