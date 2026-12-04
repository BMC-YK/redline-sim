import json
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api.auth import current_user_id
from app.api.scenarios import get_director_client
from app.db.models import ScenarioSpec, SpecSource
from app.db.session import get_db
from app.llm.client import CallMetadata, LLMResult
from app.llm.fake_client import FakeLLMClient
from app.main import app


def draft(**overrides: Any) -> str:
    """A medium (one-decoy) draft the validator accepts."""
    values: dict[str, Any] = {
        "title": "Orders Start Failing Checkouts",
        "alert_text": "Checkout error rate rose above its threshold.",
        "learning_goal": "Spot a starved database behind checkout errors.",
        "true_cause": "Orders' database pool was shrunk, so checkouts wait and fail.",
        "fault_kind": "f1_db_failure",
        "delay_ms": None,
        "leak_kib_per_request": None,
        "decoys": [
            {
                "kind": "d2_innocent_deploy",
                "service": "inventory",
                "message": None,
                "version": "v2.4.1",
                "delay_ms": None,
                "explanation": "Inventory's deploy only changed product labels.",
            }
        ],
    }
    return json.dumps(values | overrides)


def post(
    monkeypatch: pytest.MonkeyPatch, replies: list[Any], titles: list[str] | None = None
) -> tuple[Any, list[ScenarioSpec], FakeLLMClient]:
    db = MagicMock(spec=Session)
    db.scalars.return_value = titles or []
    saved: list[ScenarioSpec] = []

    def add(row: ScenarioSpec) -> None:
        row.id = 41
        saved.append(row)

    db.add.side_effect = add
    fake = FakeLLMClient(replies)
    monkeypatch.setenv("RED_DIRECTOR_MODEL", "test-model")
    monkeypatch.setitem(app.dependency_overrides, current_user_id, lambda: "test-user")
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    monkeypatch.setitem(app.dependency_overrides, get_director_client, lambda: fake)
    with TestClient(app) as client:
        response = client.post("/scenarios/generate", json={"difficulty": "medium"})
    return response, saved, fake


def test_a_generated_spec_is_built_by_code_saved_and_summarized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    usage = CallMetadata("test-model", 1, None, 900, None, 300, Decimal("0.0012"))
    response, saved, fake = post(monkeypatch, [LLMResult(draft(), usage)])

    assert response.status_code == 201
    # Only a summary: never the answer key or the fault.
    assert response.json() == {
        "id": 41,
        "title": "Orders Start Failing Checkouts",
        "difficulty": "medium",
        "generated": True,
    }
    row = saved[0]
    assert (row.source, row.validated) == (SpecSource.generated, True)
    # The fix and single-valued settings come from code, never from the model.
    assert row.fault == {"kind": "f1_db_failure", "pool_size": 1}
    assert row.answer_key["correct_fix"] == "revert_orders_db_config"
    assert row.decoys == [
        {"kind": "d2_innocent_deploy", "service": "inventory", "version": "v2.4.1"}
    ]
    assert (row.generation_input_tokens, row.generation_output_tokens) == (900, 300)
    assert row.generation_cost_usd == Decimal("0.0012")
    request = json.loads(fake.calls[0].prompt)
    assert request["required_decoys"] == 1 and request["problems_with_your_last_draft"] == []


def test_a_rejected_draft_is_regenerated_with_the_reasons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    leaky = draft(title="Database Pool Exhausted")  # gives the cause away
    response, saved, fake = post(monkeypatch, [leaky, draft()])

    assert response.status_code == 201
    assert len(fake.calls) == 2
    problems = json.loads(fake.calls[1].prompt)["problems_with_your_last_draft"]
    assert any("gives the cause away" in problem for problem in problems)
    assert saved[0].title == "Orders Start Failing Checkouts"


def test_after_two_regenerations_it_gives_up_and_saves_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    no_decoys = draft(decoys=[])  # a medium scenario needs one
    response, saved, fake = post(monkeypatch, [no_decoys, no_decoys, no_decoys])

    assert response.status_code == 502
    assert response.json()["detail"] == "Couldn't generate a valid scenario. Try again."
    assert len(fake.calls) == 3
    assert saved == []


def test_a_title_already_in_the_library_is_regenerated(monkeypatch: pytest.MonkeyPatch) -> None:
    taken = ["orders start failing checkouts"]
    response, saved, fake = post(
        monkeypatch, [draft(), draft(title="Checkouts Stall at Orders")], taken
    )
    assert response.status_code == 201
    assert "orders start failing checkouts" in json.loads(fake.calls[0].prompt)["existing_titles"]
    assert saved[0].title == "Checkouts Stall at Orders"


def test_settings_a_draft_leaves_out_are_regenerated(monkeypatch: pytest.MonkeyPatch) -> None:
    slow = draft(fault_kind="f4_slow_dependency", delay_ms=None, title="Checkout Crawls")
    fixed = draft(fault_kind="f4_slow_dependency", delay_ms=2500, title="Checkout Crawls")
    response, saved, fake = post(monkeypatch, [slow, fixed])
    assert response.status_code == 201
    problems = json.loads(fake.calls[1].prompt)["problems_with_your_last_draft"]
    assert any("delay_ms" in problem for problem in problems)
    assert saved[0].fault == {"kind": "f4_slow_dependency", "delay_ms": 2500}
