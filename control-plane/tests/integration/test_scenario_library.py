import os
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from importlib import import_module
from pathlib import Path
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema

from app.api.auth import current_user_id
from app.db import session
from app.db.models import Base, ScenarioSpec, SpecSource
from app.db.session import get_db
from app.main import app
from app.scenarios.curated import SPEC_DIRECTORY, CuratedImportError, import_curated, main
from app.scenarios.factory import build_commands
from app.scenarios.spec import ScenarioDefinition


def test_downgrade_preserves_imported_scenario_keys(sessions: sessionmaker[Session]) -> None:
    with sessions() as db:
        original = import_curated(db)
    migration = import_module("migrations.versions.2026_11_24_1800-a82cef402a25_curated_key")
    with sessions.begin() as db, pytest.raises(DBAPIError, match="Cannot downgrade"):
        with Operations.context(MigrationContext.configure(db.connection())):
            migration.downgrade()
    with sessions() as db:
        assert import_curated(db) == original


@pytest.fixture
def sessions() -> Iterator[sessionmaker[Session]]:
    url = os.environ.get("RL25_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set RL25_TEST_DATABASE_URL to run the Postgres scenario library tests.")
    schema = f"rl25_{uuid4().hex}"
    admin = create_engine(url)
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    try:
        with admin.begin() as connection:
            connection.execute(CreateSchema(schema))
        Base.metadata.create_all(engine)
        yield sessionmaker(engine)
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.execute(DropSchema(schema, cascade=True, if_exists=True))
        admin.dispose()


def test_curated_cli_rejects_empty_directory(
    sessions: sessionmaker[Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(session, "SessionLocal", sessions)
    monkeypatch.setattr(sys, "argv", ["curated", "--directory", str(tmp_path)])

    with pytest.raises(SystemExit) as error:
        main()

    assert error.value.code == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "no curated scenario YAML files found" in output.err


def test_import_and_public_list(sessions: sessionmaker[Session], tmp_path: Path) -> None:
    def seed() -> dict[str, int]:
        with sessions() as db:
            return import_curated(db)

    def override_db() -> Iterator[Session]:
        with sessions() as db:
            yield db

    app.dependency_overrides[get_db] = override_db
    try:
        with TestClient(app) as client:
            assert client.get("/scenarios").status_code == 401
            app.dependency_overrides[current_user_id] = lambda: "trainee"
            assert client.get("/scenarios").json() == []
            with ThreadPoolExecutor(max_workers=2) as executor:
                first, second = [
                    future.result() for future in (executor.submit(seed), executor.submit(seed))
                ]
            assert first == second == seed()

            with sessions() as db:
                rows = db.scalars(select(ScenarioSpec).order_by(ScenarioSpec.id)).all()
                assert len(rows) == 5
                public = [
                    {
                        "id": row.id,
                        "title": row.title,
                        "difficulty": row.difficulty.value,
                        "generated": False,
                    }
                    for row in rows
                ]
                for row in rows:
                    spec = ScenarioDefinition.model_validate(
                        {field: getattr(row, field) for field in ScenarioDefinition.model_fields}
                    )
                    assert build_commands(spec)[0].settings["kind"] == row.fault["kind"]
                db.add(
                    ScenarioSpec(
                        title="Unvalidated draft",
                        difficulty=rows[0].difficulty,
                        learning_goal=rows[0].learning_goal,
                        fault=rows[0].fault,
                        alert_text=rows[0].alert_text,
                        answer_key=rows[0].answer_key,
                        source=SpecSource.generated,
                    )
                )
                db.commit()

            assert client.get("/scenarios").json() == public
            properties = client.get("/openapi.json").json()["components"]["schemas"][
                "ScenarioSummary"
            ]["properties"]
            # Never anything from the answer key; "generated" only says who made it.
            assert set(properties) == {"id", "title", "difficulty", "generated"}

            original = (SPEC_DIRECTORY / "f1_db_failure.yaml").read_text(encoding="utf-8")
            (tmp_path / "new.yaml").write_text(
                original.replace("orders-db-pool-v1", "aaa-new-v1"), encoding="utf-8"
            )
            (tmp_path / "changed.yaml").write_text(
                original.replace("Checkout errors increased.", "New alert."), encoding="utf-8"
            )
            with sessions() as db, pytest.raises(CuratedImportError, match="has changed"):
                import_curated(db, tmp_path)
            (tmp_path / "changed.yaml").write_text("invalid: true", encoding="utf-8")
            with sessions() as db, pytest.raises(CuratedImportError, match="changed.yaml"):
                import_curated(db, tmp_path)
            assert client.get("/scenarios").json() == public

            renamed = tmp_path / "renamed"
            renamed.mkdir()
            (renamed / "f1.yaml").write_text(
                original.replace("title: Checkout Errors Spike", "title: Renamed Drill"),
                encoding="utf-8",
            )
            with sessions() as db:
                assert import_curated(db, renamed) == {
                    "orders-db-pool-v1": first["orders-db-pool-v1"]
                }
            listed = {item["id"]: item["title"] for item in client.get("/scenarios").json()}
            assert listed[first["orders-db-pool-v1"]] == "Renamed Drill"
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(current_user_id, None)


def test_generated_scenario_is_saved_and_returns_only_summary(
    sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from app.api.auth import current_user_id
    from app.api.scenarios import get_director_client
    from app.llm.fake_client import FakeLLMClient

    draft = {
        "title": "Checkout Grinds to a Halt",
        "alert_text": "Checkout latency rose above its threshold.",
        "learning_goal": "Trace slow checkouts to a slow downstream service.",
        "true_cause": "Inventory answers slowly, so Orders waits on it.",
        "fault_kind": "f4_slow_dependency",
        "delay_ms": 3000,
        "leak_kib_per_request": None,
        "decoys": [],
    }
    fake = FakeLLMClient([json.dumps(draft)])

    def override_db() -> Iterator[Session]:
        with sessions() as db:
            yield db

    monkeypatch.setenv("RED_DIRECTOR_MODEL", "test-model")
    monkeypatch.setitem(app.dependency_overrides, current_user_id, lambda: "test-user")
    monkeypatch.setitem(app.dependency_overrides, get_db, override_db)
    monkeypatch.setitem(app.dependency_overrides, get_director_client, lambda: fake)

    with TestClient(app) as client:
        response = client.post("/scenarios/generate", json={"difficulty": "easy"})
        listed = client.get("/scenarios").json()
    assert response.status_code == 201
    summary = response.json()
    assert summary == {
        "id": summary["id"],
        "title": "Checkout Grinds to a Halt",
        "difficulty": "easy",
        "generated": True,
    }
    assert {
        "id": summary["id"],
        "title": "Checkout Grinds to a Halt",
        "difficulty": "easy",
        "generated": True,
    } in listed  # no answer key in the library either

    with sessions() as db:
        saved = db.get(ScenarioSpec, summary["id"])
        assert saved is not None
        assert saved.source is SpecSource.generated
        assert saved.validated is True
        assert saved.fault == {"kind": "f4_slow_dependency", "delay_ms": 3000}
        assert saved.decoys == []
        assert saved.answer_key == {
            "true_cause": "Inventory answers slowly, so Orders waits on it.",
            "correct_fix": "enable_orders_timeout_fallback",
            "decoy_explanations": {},
        }
