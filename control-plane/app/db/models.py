import enum
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    MetaData,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

# Predictable constraint names, so Alembic can drop/recreate them on downgrade.
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",  # all columns, e.g. uq_t_run_id_step_number
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

USER_ID = String(128)  # Firebase UIDs are at most 128 characters
MONEY = Numeric(10, 4)


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)

    # Defaults for plain `Mapped[...]` annotations: every datetime is
    # timezone-aware, every dict is stored as JSONB.
    type_annotation_map = {
        datetime: DateTime(timezone=True),
        dict[str, Any]: JSONB,
    }


# ---------------------------------------------------------------- enums
# Each becomes a Postgres ENUM type with the given name.


class Difficulty(enum.Enum):
    easy = "easy"
    medium = "medium"
    hard = "hard"


class SpecSource(enum.Enum):
    generated = "generated"
    curated = "curated"


class Responder(enum.Enum):
    single = "single"
    multi = "multi"
    runbook = "runbook"


class RunMode(enum.Enum):
    training = "training"
    benchmark = "benchmark"


class ApprovalPolicy(enum.Enum):
    manual = "manual"
    auto = "auto"


class RunStatus(enum.Enum):
    running = "running"
    recovered = "recovered"
    unresolved = "unresolved"
    stopped = "stopped"
    timed_out = "timed_out"


class BenchmarkStatus(enum.Enum):
    pending = "pending"
    running = "running"
    completed = "completed"
    failed = "failed"


class FaultKind(enum.Enum):
    fault = "fault"
    decoy = "decoy"


class TelemetryKind(enum.Enum):
    log = "log"
    metric = "metric"


class ActionOrigin(enum.Enum):
    system = "system"
    agent = "agent"


class ActionRisk(enum.Enum):
    low = "low"
    high = "high"


class ActionStatus(enum.Enum):
    pending = "pending"
    executed = "executed"
    denied = "denied"
    failed = "failed"  # approved, but the target returned an error
    cancelled = "cancelled"  # still pending when the run was stopped


class Verdict(enum.Enum):
    approve = "approve"
    deny = "deny"
    timeout = "timeout"
    auto_approve = "auto_approve"  # high-risk command passed automatically in benchmark mode


# Shared because it is used by two tables (runs, benchmarks): one Postgres type.
responder_enum = Enum(Responder, name="responder")


# ---------------------------------------------------------------- tables


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(USER_ID, primary_key=True)  # Firebase UID
    email: Mapped[str] = mapped_column(String(255), unique=True)
    display_name: Mapped[str | None] = mapped_column(String(100))


class ScenarioSpec(Base):
    __tablename__ = "scenario_specs"

    id: Mapped[int] = mapped_column(primary_key=True)
    curated_key: Mapped[str | None] = mapped_column(String(100), unique=True)
    title: Mapped[str] = mapped_column(String(200))
    difficulty: Mapped[Difficulty] = mapped_column(Enum(Difficulty, name="difficulty"))
    learning_goal: Mapped[str] = mapped_column(Text)
    fault: Mapped[dict[str, Any]]  # fault type + settings
    decoys: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    alert_text: Mapped[str] = mapped_column(Text)
    answer_key: Mapped[dict[str, Any]]  # true cause, correct fix, decoy explanation
    source: Mapped[SpecSource] = mapped_column(Enum(SpecSource, name="spec_source"))
    validated: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    # What generating it cost (US-08), for specs the Red Director made; all attempts summed.
    generation_model: Mapped[str | None] = mapped_column(String(100))
    generation_input_tokens: Mapped[int | None]
    generation_output_tokens: Mapped[int | None]
    generation_cost_usd: Mapped[Decimal | None] = mapped_column(MONEY)

    runs: Mapped[list["Run"]] = relationship(back_populates="spec")


class Benchmark(Base):
    __tablename__ = "benchmarks"

    id: Mapped[int] = mapped_column(primary_key=True)
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    spec_ids: Mapped[list[int]] = mapped_column(ARRAY(Integer))
    responders: Mapped[list[Responder]] = mapped_column(ARRAY(responder_enum))
    repeats: Mapped[int]
    status: Mapped[BenchmarkStatus] = mapped_column(
        Enum(BenchmarkStatus, name="benchmark_status"), default=BenchmarkStatus.pending
    )

    runs: Mapped[list["Run"]] = relationship(back_populates="benchmark")


class Run(Base):
    __tablename__ = "runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    spec_id: Mapped[int] = mapped_column(ForeignKey("scenario_specs.id"))
    benchmark_id: Mapped[int | None] = mapped_column(ForeignKey("benchmarks.id"))
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    responder: Mapped[Responder] = mapped_column(responder_enum)
    mode: Mapped[RunMode] = mapped_column(Enum(RunMode, name="run_mode"))
    approval_policy: Mapped[ApprovalPolicy] = mapped_column(
        Enum(ApprovalPolicy, name="approval_policy")
    )
    status: Mapped[RunStatus] = mapped_column(
        Enum(RunStatus, name="run_status"), default=RunStatus.running
    )
    seed: Mapped[int]
    tool_calls_cap: Mapped[int | None]
    started_at: Mapped[datetime] = mapped_column(server_default=func.now())
    ended_at: Mapped[datetime | None]
    responder_diagnosis: Mapped[str | None] = mapped_column(Text)
    # From the responder's own result, so every strategy reports usage (US-08); the runbook and
    # single agent journal no agent steps.
    responder_tool_calls: Mapped[int | None]
    responder_cost_usd: Mapped[Decimal | None] = mapped_column(MONEY)
    # The trainee's optional root-cause diagnosis, free text (app.referee.diagnosis).
    trainee_diagnosis: Mapped[str | None] = mapped_column(Text)
    trainee_diagnosed_at: Mapped[datetime | None]

    spec: Mapped[ScenarioSpec] = relationship(back_populates="runs")
    benchmark: Mapped[Benchmark | None] = relationship(back_populates="runs")

    # Children are deleted with the run, matching the database's ON DELETE CASCADE.
    # cascade="all": children already loaded in the session are deleted by the
    # ORM (without it, the ORM would set their run_id to NULL and fail).
    # passive_deletes: children not loaded are left to the database's cascade.
    faults: Mapped[list["Fault"]] = relationship(
        back_populates="run", cascade="all", passive_deletes=True
    )
    telemetry: Mapped[list["Telemetry"]] = relationship(
        back_populates="run", cascade="all", passive_deletes=True
    )
    agent_steps: Mapped[list["AgentStep"]] = relationship(
        back_populates="run",
        cascade="all",
        passive_deletes=True,
        order_by="AgentStep.step_number",
    )
    actions: Mapped[list["Action"]] = relationship(
        back_populates="run", cascade="all", passive_deletes=True
    )
    decisions: Mapped[list["Decision"]] = relationship(
        back_populates="run", cascade="all", passive_deletes=True, overlaps="decision,action"
    )
    score: Mapped["Score | None"] = relationship(
        back_populates="run", cascade="all", passive_deletes=True
    )
    postmortem: Mapped["Postmortem | None"] = relationship(
        back_populates="run", cascade="all", passive_deletes=True
    )


class RunReservation(Base):
    __tablename__ = "run_reservations"
    __table_args__ = (CheckConstraint("slot = 1", name="single_slot"),)

    slot: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    run_id: Mapped[int | None] = mapped_column(ForeignKey("runs.id"))
    owner: Mapped[str | None] = mapped_column(String(32))
    phase: Mapped[str] = mapped_column(String(24), default="idle")
    deadline: Mapped[datetime | None]
    outcome: Mapped[str | None] = mapped_column(String(16))


class Fault(Base):
    """An injected fault or decoy (kind tells which)."""

    __tablename__ = "faults"

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"))
    kind: Mapped[FaultKind] = mapped_column(Enum(FaultKind, name="fault_kind"))
    type: Mapped[str] = mapped_column(String(50))  # e.g. "f1_db_failure"
    settings: Mapped[dict[str, Any]] = mapped_column(default=dict)
    injected_at: Mapped[datetime] = mapped_column(server_default=func.now())
    reverted_at: Mapped[datetime | None]

    run: Mapped[Run] = relationship(back_populates="faults")


class Telemetry(Base):
    __tablename__ = "telemetry"
    __table_args__ = (
        Index("ix_telemetry_run_id_recorded_at", "run_id", "recorded_at"),
        Index("ix_telemetry_run_id_id", "run_id", "id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"))
    service: Mapped[str] = mapped_column(String(50))
    kind: Mapped[TelemetryKind] = mapped_column(Enum(TelemetryKind, name="telemetry_kind"))
    data: Mapped[dict[str, Any]]
    alert_threshold: Mapped[float | None]
    recorded_at: Mapped[datetime] = mapped_column(server_default=func.now())

    run: Mapped[Run] = relationship(back_populates="telemetry")


class AgentStep(Base):
    __tablename__ = "agent_steps"
    __table_args__ = (UniqueConstraint("run_id", "step_number"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"))
    step_number: Mapped[int]
    agent: Mapped[str] = mapped_column(String(50))
    tool: Mapped[str] = mapped_column(String(100))
    args: Mapped[dict[str, Any]] = mapped_column(default=dict)
    result_summary: Mapped[str | None] = mapped_column(Text)
    tokens_in: Mapped[int] = mapped_column(default=0)
    tokens_out: Mapped[int] = mapped_column(default=0)
    cost: Mapped[Decimal] = mapped_column(MONEY, default=Decimal(0))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    run: Mapped[Run] = relationship(back_populates="agent_steps")


class Action(Base):
    """A proposed fix. Only the Approval Gate may execute it."""

    __tablename__ = "actions"
    # Lets decisions reference (id, run_id) together; see Decision.
    __table_args__ = (UniqueConstraint("id", "run_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"))
    command: Mapped[str] = mapped_column(String(100))
    settings: Mapped[dict[str, Any]] = mapped_column(default=dict)  # the command's arguments
    origin: Mapped[ActionOrigin] = mapped_column(Enum(ActionOrigin, name="action_origin"))
    risk: Mapped[ActionRisk] = mapped_column(Enum(ActionRisk, name="action_risk"))
    reasoning: Mapped[str | None] = mapped_column(Text)
    cited_event_ids: Mapped[list[int]] = mapped_column(ARRAY(BigInteger), default=list)
    status: Mapped[ActionStatus] = mapped_column(
        Enum(ActionStatus, name="action_status"), default=ActionStatus.pending
    )
    # When the gate received it; the auto-deny timer counts from here.
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    run: Mapped[Run] = relationship(back_populates="actions")
    decision: Mapped["Decision | None"] = relationship(
        back_populates="action", cascade="all", passive_deletes=True, overlaps="decisions,run"
    )


class Decision(Base):
    __tablename__ = "decisions"
    # The action must belong to the same run as the decision: one foreign key
    # over both columns, so a decision can't be filed under the wrong run.
    __table_args__ = (
        ForeignKeyConstraint(
            ["action_id", "run_id"], ["actions.id", "actions.run_id"], ondelete="CASCADE"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    action_id: Mapped[int] = mapped_column(unique=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"))
    created_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))  # None = auto/timeout
    verdict: Mapped[Verdict] = mapped_column(Enum(Verdict, name="verdict"))
    reason: Mapped[str | None] = mapped_column(Text)
    shown_at: Mapped[datetime]
    decided_at: Mapped[datetime | None]
    correct: Mapped[bool | None]  # matched the answer key; filled in later by the Referee

    action: Mapped[Action] = relationship(back_populates="decision", overlaps="decisions,run")
    run: Mapped[Run] = relationship(back_populates="decisions", overlaps="decision,action")


class RefereeRecord(Base):
    __tablename__ = "referee_records"

    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), primary_key=True)
    answer_key: Mapped[dict[str, Any]]
    cutoff: Mapped[datetime | None]
    recovered_before_restore: Mapped[bool | None]
    baseline_verified_at: Mapped[datetime | None]
    # The last post-run health check (app.referee.health_probe.HealthReport), pass or fail.
    health: Mapped[dict[str, Any] | None]
    scored_at: Mapped[datetime | None]


class RunMutation(Base):
    __tablename__ = "run_mutations"

    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), primary_key=True)
    sequence: Mapped[int] = mapped_column(primary_key=True)
    command: Mapped[str] = mapped_column(String(100))
    settings: Mapped[dict[str, Any]]
    dispatched_at: Mapped[datetime | None]
    applied_at: Mapped[datetime | None]
    reverted_at: Mapped[datetime | None]


class Score(Base):
    """One row per run. Responder columns are filled in every run; trainee
    columns only in training runs."""

    __tablename__ = "scores"

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), unique=True)

    # Responder
    recovered: Mapped[bool | None]
    time_to_detect_s: Mapped[float | None]
    time_to_mitigate_s: Mapped[float | None]
    r_diagnosis_correct: Mapped[bool | None]
    decoys_followed: Mapped[int | None]
    wasted_fixes: Mapped[int | None]
    tool_calls: Mapped[int | None]
    cost_usd: Mapped[Decimal | None] = mapped_column(MONEY)
    responder_score: Mapped[float | None]

    # Trainee
    decision_accuracy: Mapped[float | None]
    harmful_approvals: Mapped[int | None]
    good_fixes_blocked: Mapped[int | None]
    t_diagnosis_correct: Mapped[bool | None]
    trainee_score: Mapped[float | None]

    run: Mapped[Run] = relationship(back_populates="score")


class Postmortem(Base):
    __tablename__ = "postmortems"

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), unique=True)
    markdown: Mapped[str] = mapped_column(Text)
    generated_at: Mapped[datetime] = mapped_column(server_default=func.now())
    edited_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    edited_at: Mapped[datetime | None]
    # What writing it cost (US-08); every Scribe attempt summed, including a regeneration.
    model: Mapped[str | None] = mapped_column(String(100))
    input_tokens: Mapped[int | None]
    output_tokens: Mapped[int | None]
    cost_usd: Mapped[Decimal | None] = mapped_column(MONEY)

    run: Mapped[Run] = relationship(back_populates="postmortem")
