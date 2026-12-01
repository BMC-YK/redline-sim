from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api.auth import current_user_id
from app.db.models import ScenarioSpec, SpecSource
from app.db.session import get_db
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

    def choose(menu: dict[str, str]) -> str:
        return next(iter(menu)) if valid else "outside-menu"

    db.add.side_effect = add
    monkeypatch.setitem(app.dependency_overrides, current_user_id, lambda: "test-user")
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    monkeypatch.setattr(director, "choose_with_model", choose)

    with TestClient(app) as client:
        response = client.post("/scenarios/generate", json={"difficulty": "hard"})

    assert response.status_code == status
    if valid:
        assert set(response.json()) == {"id", "title", "difficulty"}
        assert response.json()["id"] == 41
        assert saved[0].source is SpecSource.generated
        assert saved[0].validated is True
        assert saved[0].answer_key["correct_fix"] == "enable_orders_timeout_fallback"
    else:
        assert saved == []
