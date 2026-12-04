"""Validate and import immutable curated scenarios with python -m app.scenarios.curated."""

import argparse
from collections.abc import Hashable
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session
from yaml.nodes import MappingNode

from app.db.models import ScenarioSpec, SpecSource
from app.scenarios.spec import CuratedScenario

SPEC_DIRECTORY = Path(__file__).with_name("specs")


class CuratedImportError(ValueError):
    """A curated file or existing database row conflicts with the import."""


class UniqueKeyLoader(yaml.SafeLoader):
    def construct_mapping(self, node: MappingNode, deep: bool = False) -> dict[Hashable, Any]:
        mapping: dict[Hashable, Any] = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str):
                raise CuratedImportError(f"expected a string mapping key at {key_node.start_mark}")
            if key in mapping:
                raise CuratedImportError(f"duplicate mapping key {key!r} at {key_node.start_mark}")
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


def load_curated(directory: Path = SPEC_DIRECTORY) -> list[CuratedScenario]:
    if not directory.is_dir():
        raise CuratedImportError(f"{directory}: expected a scenario directory")
    specs: dict[str, CuratedScenario] = {}
    for path in sorted(directory.glob("*.yaml")):
        try:
            spec = CuratedScenario.model_validate(
                yaml.load(path.read_text(encoding="utf-8"), Loader=UniqueKeyLoader)
            )
            if spec.slug in specs:
                raise CuratedImportError(f"duplicate curated key {spec.slug!r}")
        except (OSError, ValueError, yaml.YAMLError) as exc:
            raise CuratedImportError(f"{path}: {exc}") from exc
        specs[spec.slug] = spec
    return list(specs.values())


# A title only names the scenario. Renaming one keeps its ID, and past runs keep their
# fault and answer key, so it can change in place. Any other change needs a new key.
DISPLAY_FIELDS = ("title",)


def import_curated(db: Session, directory: Path = SPEC_DIRECTORY) -> dict[str, int]:
    specs = load_curated(directory)
    ids: dict[str, int] = {}
    with db.begin():
        for spec in sorted(specs, key=lambda item: item.slug):
            values = spec.model_dump(mode="json", exclude={"slug"})
            values.update(difficulty=spec.difficulty, source=SpecSource.curated, validated=True)
            statement = (
                insert(ScenarioSpec)
                .values(curated_key=spec.slug, **values)
                .on_conflict_do_nothing(index_elements=[ScenarioSpec.curated_key])
                .returning(ScenarioSpec.id)
            )
            new_id = db.scalar(statement)
            if new_id is not None:
                ids[spec.slug] = new_id
                continue
            existing = db.scalars(
                select(ScenarioSpec).where(ScenarioSpec.curated_key == spec.slug).with_for_update()
            ).one()
            if any(
                getattr(existing, name) != value
                for name, value in values.items()
                if name not in DISPLAY_FIELDS
            ):
                raise CuratedImportError(f"{spec.slug!r} has changed. Use a new curated key.")
            for name in DISPLAY_FIELDS:
                setattr(existing, name, values[name])
            ids[spec.slug] = existing.id
    return ids


def main() -> None:
    from app.db.session import SessionLocal

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, default=SPEC_DIRECTORY)
    args = parser.parse_args()
    try:
        with SessionLocal() as db:
            ids = import_curated(db, args.directory)
        if not ids:
            raise CuratedImportError(f"{args.directory}: no curated scenario YAML files found")
    except CuratedImportError as exc:
        parser.exit(1, f"{exc}\n")
    for key, scenario_id in ids.items():
        print(f"{key}: {scenario_id}")


if __name__ == "__main__":
    main()
