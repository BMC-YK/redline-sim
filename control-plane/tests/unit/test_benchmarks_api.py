import pytest
from pydantic import ValidationError

from app.api.benchmarks import StartBenchmark


def test_start_benchmark_requires_at_least_one_spec() -> None:
    with pytest.raises(ValidationError, match="spec_ids"):
        StartBenchmark.model_validate({"spec_ids": [], "responders": ["single"], "repeats": 1})


def test_start_benchmark_requires_at_least_one_responder() -> None:
    with pytest.raises(ValidationError, match="responders"):
        StartBenchmark.model_validate({"spec_ids": [1], "responders": [], "repeats": 1})


def test_start_benchmark_requires_at_least_one_repeat() -> None:
    with pytest.raises(ValidationError, match="repeats"):
        StartBenchmark.model_validate({"spec_ids": [1], "responders": ["single"], "repeats": 0})


def test_start_benchmark_rejects_unknown_responder() -> None:
    with pytest.raises(ValidationError, match="responders"):
        StartBenchmark.model_validate(
            {"spec_ids": [1], "responders": ["nonexistent"], "repeats": 1}
        )
