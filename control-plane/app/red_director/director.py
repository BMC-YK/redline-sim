"""The Red Director (RL-48, FR-17, US-11): generates a new scenario spec at a chosen difficulty.

The model fills a draft through OpenAI structured outputs, choosing only from the fault and
decoy menus (an enum per kind) and writing the scenario's words: a symptom-based title, the
alert text, a learning goal, the true cause and why each decoy misleads. Code then builds the
spec: the correct fix always comes from the fault (never from the model), and so do the
settings that have one allowed value. The validator (RL-49, FR-18) checks the result; a
rejected draft is regenerated up to two times, each time told what was wrong.
"""

import json
from collections.abc import Collection
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.db.models import Difficulty
from app.llm.client import CallMetadata, LLMClient, LLMError
from app.red_director.validator import DECOYS_BY_DIFFICULTY, MAX_ATTEMPTS, spec_problems
from app.scenarios.spec import EXPECTED_FIXES, ScenarioDefinition

FaultKind = Literal[
    "f1_db_failure", "f2_bad_deploy", "f3_crash_loop", "f4_slow_dependency", "f5_cache_outage"
]
DecoyKind = Literal[
    "d1_noisy_warnings", "d2_innocent_deploy", "d3_slow_side_endpoint", "d4_misleading_alert"
]
ServiceName = Literal["storefront", "orders", "inventory"]

# What each menu item does, so the model can write a matching alert, cause and explanation.
FAULT_MENU = {
    "f1_db_failure": "Orders' database connection pool shrinks to one connection: checkout "
    "errors on Orders and Storefront; Orders logs 'QueuePool limit reached'.",
    "f2_bad_deploy": "A Storefront deploy ships a broken config that points at a closed port: "
    "Storefront checkout errors right after a deploy line; Orders and Inventory lose traffic.",
    "f3_crash_loop": "Inventory leaks memory per request (leak_kib_per_request, 1-65536) until "
    "it crashes and restarts, again and again: memory climbs, checkout errors spike.",
    "f4_slow_dependency": "Inventory's checkout calls slow down by delay_ms (100-10000): Orders "
    "and Storefront checkout latency climbs; above 5000 ms, Orders times out.",
    "f5_cache_outage": "Storefront's Redis cache becomes unreachable: every request falls "
    "through to the database, so latency rises on every service.",
}
DECOY_MENU = {
    "d1_noisy_warnings": "A service logs a harmless, repeating warning (service, message).",
    "d2_innocent_deploy": "A harmless deploy line on a service (service, version).",
    "d3_slow_side_endpoint": "Storefront's /catalog page slows by delay_ms (100-5000), off the "
    "checkout path.",
    "d4_misleading_alert": "The alert's text names the wrong thing (message).",
}
SUBTLETY = {
    Difficulty.easy: "Make the symptoms clear and strong.",
    Difficulty.medium: "Make the symptoms noticeable but not obvious.",
    Difficulty.hard: "Make the symptoms subtle (for example a smaller delay or slower leak) "
    "and the decoys convincing.",
}

INSTRUCTIONS = """You design incident drills for a checkout system with three services: Storefront
calls Orders, Orders calls Inventory, and Storefront caches products in Redis. Pick one fault
and the required number of decoys from the menus, then write the drill.
- title: what the trainee notices (a symptom), never the cause or a fix, in Title Case, at most
  six words. It must differ from the existing titles you are given.
- alert_text: one sentence a monitoring alert would say about the symptom.
- learning_goal: one sentence on what the trainee should learn to recognize.
- true_cause: one or two sentences on what actually broke.
- Each decoy's explanation: one sentence on why it looked suspicious but wasn't the cause.
- Never write internal names (like f1_db_failure, d2_innocent_deploy or rollback_deployment)
  in any text, and never make a decoy message repeat the fault's own log phrases.
- Fill a setting only when its menu item uses it; otherwise set it to null."""


class DraftDecoy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: DecoyKind
    service: ServiceName | None = Field(description="d1 and d2 only")
    message: str | None = Field(description="d1 and d4 only")
    version: str | None = Field(description="d2 only, like v2.4.1")
    delay_ms: int | None = Field(description="d3 only")
    explanation: str


class DraftScenario(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str
    alert_text: str
    learning_goal: str
    true_cause: str
    fault_kind: FaultKind
    delay_ms: int | None = Field(description="f4_slow_dependency only")
    leak_kib_per_request: int | None = Field(description="f3_crash_loop only")
    decoys: list[DraftDecoy]


class DirectorUnavailable(Exception):
    """Generation is not configured."""


class DirectorFailed(Exception):
    """The model failed, or every draft was rejected. ``problems`` says why."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


class Generated(BaseModel):
    """A validated spec and what generating it cost (US-08), across every attempt."""

    spec: ScenarioDefinition
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal | None


def build_spec(draft: DraftScenario, difficulty: Difficulty) -> dict[str, Any]:
    """The spec a draft describes. The fix and single-valued settings come from code."""
    fault: dict[str, Any] = {"kind": draft.fault_kind}
    if draft.fault_kind == "f1_db_failure":
        fault["pool_size"] = 1
    elif draft.fault_kind == "f2_bad_deploy":
        fault["config_version"] = "broken"
    elif draft.fault_kind == "f3_crash_loop":
        fault["leak_kib_per_request"] = draft.leak_kib_per_request
    elif draft.fault_kind == "f4_slow_dependency":
        fault["delay_ms"] = draft.delay_ms
    decoys: list[dict[str, Any]] = []
    for decoy in draft.decoys:
        fields: dict[str, Any] = {"kind": decoy.kind}
        if decoy.kind == "d1_noisy_warnings":
            fields |= {"service": decoy.service, "message": decoy.message}
        elif decoy.kind == "d2_innocent_deploy":
            fields |= {"service": decoy.service, "version": decoy.version}
        elif decoy.kind == "d3_slow_side_endpoint":
            fields |= {"endpoint": "/catalog", "delay_ms": decoy.delay_ms}
        else:
            fields |= {"message": decoy.message}
        decoys.append(fields)
    return {
        "title": draft.title,
        "difficulty": difficulty.value,
        "learning_goal": draft.learning_goal,
        "fault": fault,
        "decoys": decoys,
        "alert_text": draft.alert_text,
        "answer_key": {
            "true_cause": draft.true_cause,
            "correct_fix": EXPECTED_FIXES[draft.fault_kind],
            "decoy_explanations": {d.kind: d.explanation for d in draft.decoys},
        },
    }


async def generate_scenario(
    difficulty: Difficulty,
    client: LLMClient,
    model: str,
    existing_titles: Collection[str] = (),
) -> Generated:
    if not model.strip():
        raise DirectorUnavailable
    calls: list[CallMetadata] = []
    feedback: list[str] = []
    for _ in range(MAX_ATTEMPTS):
        request = {
            "difficulty": difficulty.value,
            "required_decoys": DECOYS_BY_DIFFICULTY[difficulty],
            "subtlety": SUBTLETY[difficulty],
            "faults": FAULT_MENU,
            "decoys": DECOY_MENU,
            "existing_titles": sorted(existing_titles),
            "problems_with_your_last_draft": feedback,
        }
        try:
            result = await client.generate_structured(
                json.dumps(request),
                DraftScenario,
                model=model,
                max_output_tokens=1500,
                instructions=INSTRUCTIONS,
            )
        except LLMError as exc:
            calls.append(exc.metadata)
            if exc.kind == "configuration":
                raise DirectorUnavailable from None
            raise DirectorFailed([f"the model request failed ({exc.kind})"]) from None
        calls.append(result.metadata)
        raw = build_spec(result.output, difficulty)
        try:
            spec = ScenarioDefinition.model_validate(raw)
        except ValidationError as error:
            feedback = [_describe(e) for e in error.errors()]
            continue
        feedback = spec_problems(spec, difficulty, existing_titles)
        if not feedback:
            return Generated(spec=spec, **_usage(calls, model))
    raise DirectorFailed(feedback)


def _describe(error: Any) -> str:
    where = ".".join(str(part) for part in error["loc"])
    return f"{where}: {error['msg']}" if where else str(error["msg"])


def _usage(calls: list[CallMetadata], model: str) -> dict[str, Any]:
    costs = [c.estimated_cost_usd for c in calls if c.estimated_cost_usd is not None]
    return {
        "model": next((c.model for c in reversed(calls) if c.model), model),
        "input_tokens": sum(c.input_tokens or 0 for c in calls),
        "output_tokens": sum(c.output_tokens or 0 for c in calls),
        "cost_usd": sum(costs, Decimal(0)) if costs else None,
    }
