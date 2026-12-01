"""Build simulator scenarios from an allowlist of curated choices."""

import json
import os
from http.client import HTTPException as HTTPTransportError
from itertools import combinations
from urllib.error import URLError
from urllib.request import Request, urlopen

from app.db.models import Difficulty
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


def choose_with_model(menu: dict[str, str]) -> str:
    key = os.environ.get("OPENAI_API_KEY")
    model = os.environ.get("RED_DIRECTOR_MODEL")
    if not key or not model:
        raise DirectorUnavailable

    request = Request(
        "https://api.openai.com/v1/responses",
        data=json.dumps(
            {
                "model": model,
                "store": False,
                "input": "Select one approved simulator scenario for a training drill. "
                + json.dumps(menu),
                "text": {
                    "format": {
                        "type": "json_schema",
                        "name": "scenario_choice",
                        "strict": True,
                        "schema": {
                            "type": "object",
                            "properties": {"choice": {"type": "string", "enum": list(menu)}},
                            "required": ["choice"],
                            "additionalProperties": False,
                        },
                    }
                },
                "max_output_tokens": 256,
            }
        ).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=20) as response:
            result = json.load(response)
        if result["status"] != "completed":
            raise DirectorFailed
        for message in result["output"]:
            for part in message.get("content", []):
                if part["type"] == "output_text":
                    selection = json.loads(part["text"])
                    return selection["choice"]
    except (URLError, OSError, HTTPTransportError, ValueError, TypeError, KeyError, AttributeError):
        raise DirectorFailed from None
    raise DirectorFailed


def generate_scenario(difficulty: Difficulty) -> ScenarioDefinition:
    choices = scenario_choices(difficulty)
    if not choices:
        raise DirectorUnavailable
    menu = {
        key: f"{spec.title}; decoys: {', '.join(decoy.kind for decoy in spec.decoys) or 'none'}"
        for key, spec in choices.items()
    }
    choice = choose_with_model(menu)
    if not isinstance(choice, str) or choice not in choices:
        raise DirectorFailed
    return choices[choice]
