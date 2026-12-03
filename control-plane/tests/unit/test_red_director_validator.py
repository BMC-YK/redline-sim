from typing import Any

import pytest
from pydantic import ValidationError

from app.red_director.validator import SpecRejected, generate_with_retries, validate_spec
from app.scenarios.curated import load_curated


def _valid_raw() -> dict[str, Any]:
    """A generated-spec payload (no `slug`) that satisfies every rule."""
    spec = next(spec for spec in load_curated() if spec.fault.kind == "f1_db_failure")
    raw = spec.model_dump(mode="json")
    del raw["slug"]
    return raw


def test_valid_spec_is_accepted() -> None:
    assert validate_spec(_valid_raw()).fault.kind == "f1_db_failure"


def test_unknown_fault_kind_is_rejected() -> None:
    raw = _valid_raw()
    raw["fault"] = {"kind": "f99_meteor_strike"}
    with pytest.raises(ValidationError, match="fault"):
        validate_spec(raw)


def test_fault_setting_out_of_range_is_rejected() -> None:
    raw = _valid_raw()
    raw["fault"] = {"kind": "f3_crash_loop", "leak_kib_per_request": 1_000_000}
    with pytest.raises(ValidationError, match="leak_kib_per_request"):
        validate_spec(raw)


def test_unknown_decoy_kind_is_rejected() -> None:
    raw = _valid_raw()
    raw["decoys"] = [{"kind": "d99_fake_outage", "message": "nope"}]
    raw["answer_key"] = {**raw["answer_key"], "decoy_explanations": {"d99_fake_outage": "nope"}}
    with pytest.raises(ValidationError, match="decoys"):
        validate_spec(raw)


def test_decoy_setting_invalid_for_its_kind_is_rejected() -> None:
    raw = _valid_raw()
    raw["decoys"] = [{"kind": "d3_slow_side_endpoint", "endpoint": "/checkout", "delay_ms": 500}]
    raw["answer_key"] = {
        **raw["answer_key"],
        "decoy_explanations": {"d3_slow_side_endpoint": "red herring"},
    }
    with pytest.raises(ValidationError, match="endpoint"):
        validate_spec(raw)


def test_too_many_decoys_is_rejected() -> None:
    raw = _valid_raw()
    decoy = {"kind": "d1_noisy_warnings", "service": "orders", "message": "hmm"}
    other = {"kind": "d2_innocent_deploy", "service": "inventory", "version": "v2"}
    third = {"kind": "d4_misleading_alert", "message": "calm down"}
    raw["decoys"] = [decoy, other, third]
    raw["answer_key"] = {
        **raw["answer_key"],
        "decoy_explanations": {
            "d1_noisy_warnings": "red herring",
            "d2_innocent_deploy": "red herring",
            "d4_misleading_alert": "red herring",
        },
    }
    with pytest.raises(ValidationError, match="decoys"):
        validate_spec(raw)


def test_duplicate_decoy_kinds_are_rejected() -> None:
    raw = _valid_raw()
    decoy = {"kind": "d1_noisy_warnings", "service": "orders", "message": "hmm"}
    raw["decoys"] = [decoy, dict(decoy)]
    raw["answer_key"] = {
        **raw["answer_key"],
        "decoy_explanations": {"d1_noisy_warnings": "red herring"},
    }
    with pytest.raises(ValidationError, match="unique"):
        validate_spec(raw)


def test_correct_fix_mismatched_with_fault_is_rejected() -> None:
    raw = _valid_raw()
    raw["answer_key"] = {**raw["answer_key"], "correct_fix": "rollback_deployment"}
    with pytest.raises(ValidationError, match="correct_fix"):
        validate_spec(raw)


def test_decoy_explanations_missing_an_entry_is_rejected() -> None:
    raw = _valid_raw()
    raw["decoys"] = [{"kind": "d1_noisy_warnings", "service": "orders", "message": "hmm"}]
    raw["answer_key"] = {**raw["answer_key"], "decoy_explanations": {}}
    with pytest.raises(ValidationError, match="answer key"):
        validate_spec(raw)


def test_unknown_difficulty_is_rejected() -> None:
    raw = _valid_raw()
    raw["difficulty"] = "nightmare"
    with pytest.raises(ValidationError, match="difficulty"):
        validate_spec(raw)


def test_unknown_service_is_rejected() -> None:
    raw = _valid_raw()
    raw["decoys"] = [{"kind": "d1_noisy_warnings", "service": "billing", "message": "hmm"}]
    raw["answer_key"] = {
        **raw["answer_key"],
        "decoy_explanations": {"d1_noisy_warnings": "red herring"},
    }
    with pytest.raises(ValidationError, match="service"):
        validate_spec(raw)


def test_generate_with_retries_succeeds_once_a_later_attempt_is_valid() -> None:
    attempts = [{"fault": {"kind": "bogus"}}, {"fault": {"kind": "bogus"}}, _valid_raw()]
    calls = iter(attempts)
    result = generate_with_retries(lambda: next(calls))
    assert result.fault.kind == "f1_db_failure"


def test_generate_with_retries_raises_after_exhausting_attempts() -> None:
    call_count = 0

    def always_bad() -> dict[str, Any]:
        nonlocal call_count
        call_count += 1
        return {"fault": {"kind": "bogus"}}

    with pytest.raises(SpecRejected) as excinfo:
        generate_with_retries(always_bad)
    assert call_count == 3
    assert len(excinfo.value.attempts) == 3
