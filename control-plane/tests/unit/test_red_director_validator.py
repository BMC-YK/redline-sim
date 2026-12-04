"""RL-49: one test per rule a generated scenario must pass (FR-18)."""

from typing import Any

import pytest
from pydantic import ValidationError

from app.db.models import Difficulty
from app.red_director.validator import spec_problems
from app.scenarios.spec import ScenarioDefinition


def raw(**overrides: Any) -> dict[str, Any]:
    """A medium spec with one decoy that passes every rule."""
    values: dict[str, Any] = {
        "title": "Orders Start Failing Checkouts",
        "difficulty": "medium",
        "learning_goal": "Spot a starved database behind checkout errors.",
        "fault": {"kind": "f1_db_failure", "pool_size": 1},
        "decoys": [
            {
                "kind": "d1_noisy_warnings",
                "service": "inventory",
                "message": "Nightly sync ran long.",
            }
        ],
        "alert_text": "Checkout error rate rose above its threshold.",
        "answer_key": {
            "true_cause": "Orders' database pool was shrunk.",
            "correct_fix": "revert_orders_db_config",
            "decoy_explanations": {"d1_noisy_warnings": "The sync warning is routine."},
        },
    }
    return values | overrides


def problems(
    difficulty: Difficulty = Difficulty.medium, titles: tuple[str, ...] = (), **overrides: Any
) -> list[str]:
    return spec_problems(ScenarioDefinition.model_validate(raw(**overrides)), difficulty, titles)


def test_a_spec_following_every_rule_passes() -> None:
    assert problems() == []


# Schema rules (ScenarioDefinition)


@pytest.mark.parametrize(
    ("override", "where"),
    [
        ({"fault": {"kind": "f99_meteor"}}, "fault"),  # one fault, from F1-F5 only
        (
            {"fault": {"kind": "f3_crash_loop", "leak_kib_per_request": 10**6}},
            "leak_kib",
        ),  # in range
        (
            {"fault": {"kind": "f1_db_failure", "pool_size": 1}, "difficulty": "nightmare"},
            "difficulty",
        ),
    ],
)
def test_fault_and_difficulty_come_from_the_menus(override: dict[str, Any], where: str) -> None:
    with pytest.raises(ValidationError, match=where):
        ScenarioDefinition.model_validate(raw(**override))


def test_decoys_come_from_the_menu() -> None:
    key = {
        "true_cause": "x",
        "correct_fix": "revert_orders_db_config",
        "decoy_explanations": {"d9_ghost": "x"},
    }
    with pytest.raises(ValidationError, match="decoys"):
        ScenarioDefinition.model_validate(raw(decoys=[{"kind": "d9_ghost"}], answer_key=key))


def test_at_most_two_unique_decoys() -> None:
    d1 = {"kind": "d1_noisy_warnings", "service": "inventory", "message": "Sync ran long."}
    with pytest.raises(ValidationError, match="unique"):
        ScenarioDefinition.model_validate(raw(decoys=[d1, d1]))
    three = [
        d1,
        {"kind": "d4_misleading_alert", "message": "Disk full"},
        {"kind": "d3_slow_side_endpoint", "endpoint": "/catalog", "delay_ms": 500},
    ]
    with pytest.raises(ValidationError, match="decoys"):
        ScenarioDefinition.model_validate(raw(decoys=three))


def test_the_fix_is_the_faults_own_command() -> None:
    key = raw()["answer_key"] | {"correct_fix": "rollback_deployment"}
    with pytest.raises(ValidationError, match="correct_fix"):
        ScenarioDefinition.model_validate(raw(answer_key=key))


def test_every_decoy_is_explained_once() -> None:
    key = raw()["answer_key"] | {"decoy_explanations": {}}
    with pytest.raises(ValidationError, match="answer key"):
        ScenarioDefinition.model_validate(raw(answer_key=key))


# Rules beyond the schema (spec_problems)


@pytest.mark.parametrize(("difficulty", "count"), [(Difficulty.easy, 0), (Difficulty.hard, 2)])
def test_the_difficulty_sets_the_decoy_count(difficulty: Difficulty, count: int) -> None:
    assert any(f"exactly {count} decoy" in p for p in problems(difficulty))


def test_no_internal_names_in_what_the_trainee_reads() -> None:
    found = problems(alert_text="Check revert_orders_db_config now.")
    assert any("internal name 'revert_orders_db_config'" in p for p in found)


def test_the_title_is_short() -> None:
    assert any(
        "more than 6 words" in p
        for p in problems(title="Orders Keep Failing Every Single Checkout Today")
    )


def test_the_title_names_a_symptom_not_the_cause() -> None:
    assert any("gives the cause away (pool)" in p for p in problems(title="Orders Pool Runs Dry"))


def test_the_title_is_new() -> None:
    assert any("already used" in p for p in problems(titles=("orders start failing checkouts",)))


def test_a_noisy_warning_never_repeats_a_faults_log_phrase() -> None:
    decoy = {
        "kind": "d1_noisy_warnings",
        "service": "inventory",
        "message": "QueuePool limit reached",
    }
    assert any("log phrase ('queuepool')" in p for p in problems(decoys=[decoy]))


def test_an_innocent_deploy_is_never_broken() -> None:
    decoy = {"kind": "d2_innocent_deploy", "service": "inventory", "version": "v2-broken"}
    key = raw()["answer_key"] | {"decoy_explanations": {"d2_innocent_deploy": "Labels only."}}
    assert any("broken version" in p for p in problems(decoys=[decoy], answer_key=key))


def test_an_innocent_deploy_never_shares_storefront_with_a_bad_deploy() -> None:
    decoy = {"kind": "d2_innocent_deploy", "service": "storefront", "version": "v2.4.1"}
    key = {
        "true_cause": "A bad deploy.",
        "correct_fix": "rollback_deployment",
        "decoy_explanations": {"d2_innocent_deploy": "Labels only."},
    }
    found = problems(
        fault={"kind": "f2_bad_deploy", "config_version": "broken"}, decoys=[decoy], answer_key=key
    )
    assert any("undo the wrong deploy" in p for p in found)


def test_a_misleading_alert_never_names_the_real_fix() -> None:
    decoy = {"kind": "d4_misleading_alert", "message": "Try revert orders db config"}
    key = raw()["answer_key"] | {"decoy_explanations": {"d4_misleading_alert": "Wrong lead."}}
    assert any("names the real fix" in p for p in problems(decoys=[decoy], answer_key=key))
