"""Validation for scenario definitions shared by the library and future generators."""

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.db.models import Difficulty

Title = Annotated[
    str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=200)
]
Text = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1)]
CuratedKey = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,99}$")]


class SpecModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DatabaseFailure(SpecModel):
    kind: Literal["f1_db_failure"]
    pool_size: Annotated[int, Field(strict=True, ge=1, le=1)]


class BadDeploy(SpecModel):
    kind: Literal["f2_bad_deploy"]
    config_version: Literal["broken"]


class CrashLoop(SpecModel):
    kind: Literal["f3_crash_loop"]
    leak_kib_per_request: Annotated[int, Field(strict=True, ge=1, le=65536)]


class SlowDependency(SpecModel):
    kind: Literal["f4_slow_dependency"]
    delay_ms: Annotated[int, Field(strict=True, ge=100, le=10000)]


class CacheOutage(SpecModel):
    kind: Literal["f5_cache_outage"]


Fault = Annotated[
    DatabaseFailure | BadDeploy | CrashLoop | SlowDependency | CacheOutage,
    Field(discriminator="kind"),
]

Service = Literal["storefront", "orders", "inventory"]


class NoisyWarnings(SpecModel):
    kind: Literal["d1_noisy_warnings"]
    service: Service
    message: Text


class InnocentDeploy(SpecModel):
    kind: Literal["d2_innocent_deploy"]
    service: Service
    version: Text


class SlowSideEndpoint(SpecModel):
    kind: Literal["d3_slow_side_endpoint"]
    endpoint: Literal["/catalog"]
    delay_ms: Annotated[int, Field(strict=True, ge=100, le=5000)]


class MisleadingAlert(SpecModel):
    kind: Literal["d4_misleading_alert"]
    message: Text


Decoy = Annotated[
    NoisyWarnings | InnocentDeploy | SlowSideEndpoint | MisleadingAlert,
    Field(discriminator="kind"),
]

EXPECTED_FIXES = {
    "f1_db_failure": "revert_orders_db_config",
    "f2_bad_deploy": "rollback_deployment",
    "f3_crash_loop": "disable_leak_and_restart",
    "f4_slow_dependency": "enable_orders_timeout_fallback",
    "f5_cache_outage": "restart_redis",
}


class AnswerKey(SpecModel):
    true_cause: Text
    correct_fix: Text
    decoy_explanations: dict[str, Text] = Field(default_factory=dict)


class ScenarioDefinition(SpecModel):
    title: Title
    difficulty: Difficulty
    learning_goal: Text
    fault: Fault
    decoys: list[Decoy] = Field(default_factory=list, max_length=2)
    alert_text: Text
    answer_key: AnswerKey

    @model_validator(mode="after")
    def validate_answer_key(self) -> Self:
        kinds = {decoy.kind for decoy in self.decoys}
        if len(kinds) != len(self.decoys):
            raise ValueError("decoy kinds must be unique")
        if self.answer_key.correct_fix != EXPECTED_FIXES[self.fault.kind]:
            raise ValueError("correct_fix must match the selected fault")
        if self.answer_key.decoy_explanations.keys() != kinds:
            raise ValueError("answer key must explain each selected decoy exactly once")
        return self


class CuratedScenario(ScenarioDefinition):
    slug: CuratedKey
