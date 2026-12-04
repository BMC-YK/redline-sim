from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, StringConstraints, with_config
from typing_extensions import TypedDict

Service = Literal["storefront", "orders", "inventory"]
MetricName = Literal[
    "checkout_error_rate", "checkout_p95_latency_ms", "request_count", "error_count", "memory_mb"
]
LogLevel = Literal["debug", "info", "warning", "error"]
LogMessage = Annotated[str, StringConstraints(min_length=1, max_length=1000, pattern=r"^[^\x00]+$")]


class EventModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Metric(EventModel):
    kind: Literal["metric"]
    name: MetricName
    value: Annotated[FiniteFloat, Field(ge=0)]


class Deployment(EventModel):
    kind: Literal["deploy"]
    version: Annotated[str, StringConstraints(min_length=1, max_length=200)]


@with_config(ConfigDict(extra="forbid", strict=True))
class ConfigValues(TypedDict, total=False):
    pool_size: Annotated[int, Field(ge=1)]
    timeout_ms: Annotated[int, Field(ge=0)]
    fallback_enabled: bool
    fallback: bool


class ConfigSnapshot(EventModel):
    kind: Literal["config"]
    values: ConfigValues


class Log(EventModel):
    kind: Literal["log"]
    level: LogLevel
    message: LogMessage
    context: Annotated[Deployment | ConfigSnapshot, Field(discriminator="kind")] | None = None


class TelemetryIn(EventModel):
    run_id: Annotated[int, Field(gt=0, le=2147483647)]
    service: Service
    data: Annotated[Metric | Log, Field(discriminator="kind")]


class TelemetryEvent(TelemetryIn):
    type: Literal["telemetry"] = "telemetry"
    id: int
    recorded_at: datetime


class AlertEvent(EventModel):
    type: Literal["alert"] = "alert"
    run_id: int
    service: Service
    telemetry_id: int
    metric: MetricName
    value: float
    threshold: float
    recorded_at: datetime
    # The alert's title. D4 (misleading alert) replaces it with a plausible wrong source.
    message: str | None = None


class AgentStepEvent(EventModel):
    """One agent step for the Live Console feed (US-03). Only the step's one-line summary is
    sent, never the conversation snapshot stored with it."""

    type: Literal["agent-step"] = "agent-step"
    run_id: int
    step_id: int
    agent: str
    phase: str
    tool: str
    summary: str | None
    recorded_at: datetime


GateStage = Literal["proposed", "approve", "deny", "timeout", "auto_approve"]


class GateEvent(EventModel):
    """An agent's proposed fix, or the decision on it. Scenario (system) commands are never
    sent: they would name the injected fault (FR-13). Whether a decision was correct is
    answer-key data and is not sent either."""

    type: Literal["gate"] = "gate"
    run_id: int
    action_id: int
    stage: GateStage
    command: str
    risk: str
    reasoning: str | None = None
    reason: str | None = None
    recorded_at: datetime


type Event = TelemetryEvent | AlertEvent | AgentStepEvent | GateEvent
