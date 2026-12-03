"""Build simulator scenarios from an allowlist of curated choices."""

import json
from enum import StrEnum
from itertools import combinations

from pydantic import BaseModel, ConfigDict, create_model

from app.db.models import Difficulty
from app.llm.client import LLMClient, LLMError
from app.scenarios.curated import load_curated
from app.scenarios.spec import ScenarioDefinition


class DirectorUnavailable(Exception):
    """Generation is not configured or there are no choices for this difficulty."""


class DirectorFailed(Exception):
    """The model request failed or returned an invalid choice."""


def scenario_choices(difficulty: Difficulty) -> dict[str, ScenarioDefinition]:
    choices = {}
    for spec in load_curated():
        if spec.difficulty != difficulty:
            continue
        for count in range(len(spec.decoys) + 1):
            for indexes in combinations(range(len(spec.decoys)), count):
                key = f"{spec.slug}:{','.join(str(index) for index in indexes)}"
                data = spec.model_dump(mode="json", exclude={"slug"})
                data["decoys"] = [data["decoys"][index] for index in indexes]
                data["answer_key"]["decoy_explanations"] = {
                    decoy["kind"]: data["answer_key"]["decoy_explanations"][decoy["kind"]]
                    for decoy in data["decoys"]
                }
                choices[key] = ScenarioDefinition.model_validate(data)
    return choices


class ScenarioSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    choice: str


async def generate_scenario(
    difficulty: Difficulty, client: LLMClient, model: str
) -> ScenarioDefinition:
    choices = scenario_choices(difficulty)
    if not choices or not model.strip():
        raise DirectorUnavailable
    menu = {
        key: f"{spec.title}; decoys: {', '.join(decoy.kind for decoy in spec.decoys) or 'none'}"
        for key, spec in choices.items()
    }
    members = {f"OPTION_{i}": key for i, key in enumerate(menu)}
    choice_type = StrEnum("MenuChoice", members)  # type: ignore[misc]
    schema = create_model(
        "StructuredScenarioSelection", __base__=ScenarioSelection, choice=(choice_type, ...)
    )
    try:
        result = await client.generate_structured(
            json.dumps(menu),
            schema,
            model=model,
            max_output_tokens=256,
            instructions="Select one approved simulator scenario for a training drill.",
        )
    except LLMError as exc:
        if exc.kind == "configuration":
            raise DirectorUnavailable from None
        raise DirectorFailed from None

    selected = choices.get(result.output.choice)
    if selected is None:
        raise DirectorFailed
    return selected
