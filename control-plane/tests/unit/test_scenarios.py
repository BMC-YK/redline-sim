from pathlib import Path

import pytest
from pydantic import ValidationError

from app.commands.base import Command
from app.scenarios.curated import CuratedImportError, load_curated
from app.scenarios.factory import build_commands
from app.scenarios.spec import CuratedScenario
from app.target.fake import FakeTargetClient


def test_curated_examples_build_commands_in_order() -> None:
    specs = load_curated()
    assert {spec.difficulty.value for spec in specs} == {"easy", "medium", "hard"}
    for spec in specs:
        commands = build_commands(spec)
        target = FakeTargetClient()
        assert target.received == []
        assert [command.name for command in commands] == [
            "inject_fault",
            *(["inject_decoy"] * len(spec.decoys)),
        ]
        for command in commands:
            Command.from_saved(command.name, command.settings).execute(target)
        assert [settings["kind"] for _, settings in target.received] == [
            spec.fault.kind,
            *(decoy.kind for decoy in spec.decoys),
        ]


@pytest.mark.parametrize(
    "bad_yaml",
    [
        "key: first\nkey: second",
        "null",
        "---\n{}\n---\n{}",
        "!!python/object/apply:builtins.str []",
    ],
)
def test_bad_yaml_names_the_file(tmp_path: Path, bad_yaml: str) -> None:
    path = tmp_path / "bad.yaml"
    path.write_text(bad_yaml, encoding="utf-8")
    with pytest.raises(CuratedImportError, match="bad.yaml"):
        load_curated(tmp_path)


def test_strict_validation_rejects_bad_settings_and_answer_key() -> None:
    spec = next(spec for spec in load_curated() if spec.fault.kind == "f1_db_failure")
    values = spec.model_dump(mode="json")
    with pytest.raises(ValidationError, match="pool_size"):
        CuratedScenario.model_validate({**values, "fault": {**values["fault"], "pool_size": True}})
    with pytest.raises(ValidationError, match="correct_fix"):
        CuratedScenario.model_validate(
            {
                **values,
                "answer_key": {**values["answer_key"], "correct_fix": "inject_fault"},
            }
        )
    decoy = {"kind": "d3_slow_side_endpoint", "endpoint": "/checkout", "delay_ms": 1000}
    with pytest.raises(ValidationError, match="endpoint"):
        CuratedScenario.model_validate({**values, "decoys": [decoy]})


def test_duplicate_curated_keys_are_rejected(tmp_path: Path) -> None:
    spec = load_curated()[0]
    for name in ("first.yaml", "second.yaml"):
        (tmp_path / name).write_text(spec.model_dump_json(), encoding="utf-8")
    with pytest.raises(CuratedImportError, match="second.yaml.*duplicate curated key"):
        load_curated(tmp_path)
