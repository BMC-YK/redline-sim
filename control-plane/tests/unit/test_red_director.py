import json
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api.auth import current_user_id
from app.api.scenarios import get_director_client
from app.db.models import Difficulty, ScenarioSpec, SpecSource
from app.db.session import get_db
from app.llm.fake_client import FakeLLMClient
from app.main import app
from app.red_director import director


@pytest.mark.parametrize(("valid", "status"), [(True, 201), (False, 502)])
def test_generated_scenario_route(
    monkeypatch: pytest.MonkeyPatch, valid: bool, status: int
) -> None:
    db = MagicMock(spec=Session)
    saved: list[ScenarioSpec] = []

    def add(row: ScenarioSpec) -> None:
        row.id = 41
        saved.append(row)

    menu = director.scenario_choices(Difficulty.hard)
    choice, expected = next(iter(menu.items()))
    fake = FakeLLMClient([json.dumps({"choice": choice if valid else "outside-menu"})])
    monkeypatch.setenv("RED_DIRECTOR_MODEL", "test-model")

    db.add.side_effect = add
    monkeypatch.setitem(app.dependency_overrides, current_user_id, lambda: "test-user")
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    monkeypatch.setitem(app.dependency_overrides, get_director_client, lambda: fake)

    with TestClient(app) as client:
        response = client.post("/scenarios/generate", json={"difficulty": "hard"})

    assert response.status_code == status
    assert len(fake.calls) == 1
    assert fake.calls[0].schema is not None
    assert choice in json.loads(fake.calls[0].prompt)
    if valid:
        assert set(response.json()) == {"id", "title", "difficulty"}
        assert response.json()["id"] == 41
        assert saved[0].source is SpecSource.generated
        assert saved[0].validated is True
        assert saved[0].fault == expected.fault.model_dump(mode="json")
        assert saved[0].answer_key == expected.answer_key.model_dump(mode="json")
        db.flush.assert_called_once()
    else:
        assert saved == []
