"""The Scribe: writes a run's postmortem once the drill is over.

It reads the run's evidence (telemetry, proposed fixes and decisions, the responder's steps,
the score and the answer key), asks the LLM for claims that each cite telemetry event ids,
renders them as markdown, and saves the result to ``postmortems`` with what it cost (US-08).
The citation check (RL-63, FR-12) rejects a draft with an uncited claim or an id that wasn't
in the evidence, and the Scribe regenerates once, told exactly which claims failed.
"""

import json
import logging
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict
from sqlalchemy import false, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool

from app.db.models import (
    Action,
    AgentStep,
    Decision,
    Postmortem,
    Run,
    RunStatus,
    Score,
    Telemetry,
    TelemetryKind,
)
from app.llm.client import CallMetadata, LLMClient, LLMError
from app.scenarios.spec import EXPECTED_FIXES, AnswerKey

PROMPT = Path(__file__).with_name("prompts") / "scribe.md"
log = logging.getLogger(__name__)
MAX_ATTEMPTS = 2  # the first draft, plus one regeneration (FR-12)
MAX_EVENTS = 200  # distinct events sent to the LLM; repeats of a log line are collapsed
MAX_STEPS = 100
NOTABLE_LEVELS = ("warning", "error")

DECOY_TITLES = {
    "d1_noisy_warnings": "Noisy Warnings",
    "d2_innocent_deploy": "Innocent Deploy",
    "d3_slow_side_endpoint": "Slow Side Endpoint",
    "d4_misleading_alert": "Misleading Alert",
}


# ------------------------------------------------------------ LLM output


class Claim(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str
    cited_event_ids: list[int]


class DecoyNote(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: str
    claims: list[Claim]


class PostmortemDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: list[Claim]
    timeline: list[Claim]
    root_cause: list[Claim]
    response: list[Claim]
    decoys: list[DecoyNote]
    follow_ups: list[str]

    def claims(self) -> Iterator[Claim]:
        """Every claim that must cite evidence (all sections except follow-ups)."""
        yield from (*self.summary, *self.timeline, *self.root_cause, *self.response)
        for note in self.decoys:
            yield from note.claims


class InvalidCitations(Exception):
    """The draft has a claim with no citation, or cites an event that was not sent."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


def citation_problems(draft: PostmortemDraft, event_ids: set[int]) -> list[str]:
    """Why the draft's citations can't be trusted; empty when every claim is supported."""
    problems = []
    for claim in draft.claims():
        if not claim.cited_event_ids:
            problems.append(f"no citation: {claim.text!r}")
        unknown = sorted(set(claim.cited_event_ids) - event_ids)
        if unknown:
            problems.append(f"unknown event ids {unknown}: {claim.text!r}")
    return problems


# ------------------------------------------------------------ evidence


class RunNotFinished(Exception):
    """The run is still going: the answer key must not be used yet."""


@dataclass(frozen=True)
class Evidence:
    run_id: int
    title: str
    alert_text: str
    responder: str
    mode: str
    status: str
    started_at: datetime
    ended_at: datetime | None
    answer_key: AnswerKey
    decoys: list[dict[str, Any]]
    events: list[dict[str, Any]]
    actions: list[dict[str, Any]]
    steps: list[dict[str, Any]]
    score: dict[str, Any] | None
    event_ids: set[int] = field(default_factory=set)


def gather_evidence(db: Session, run_id: int) -> Evidence:
    run = db.get(Run, run_id)
    if run is None:
        raise LookupError(f"run {run_id} not found")
    if run.status is RunStatus.running:
        raise RunNotFinished(run_id)
    spec = run.spec

    actions = db.scalars(select(Action).where(Action.run_id == run_id).order_by(Action.id)).all()
    decisions = {
        d.action_id: d for d in db.scalars(select(Decision).where(Decision.run_id == run_id))
    }
    cited = {event_id for action in actions for event_id in action.cited_event_ids}
    events = _select_events(db, run_id, cited)
    steps = db.scalars(
        select(AgentStep)
        .where(AgentStep.run_id == run_id)
        .order_by(AgentStep.step_number)
        .limit(MAX_STEPS)
    ).all()
    score = db.scalar(select(Score).where(Score.run_id == run_id))

    return Evidence(
        run_id=run_id,
        title=spec.title,
        alert_text=spec.alert_text,
        responder=run.responder.value,
        mode=run.mode.value,
        status=run.status.value,
        started_at=run.started_at,
        ended_at=run.ended_at,
        answer_key=AnswerKey.model_validate(spec.answer_key),
        decoys=list(spec.decoys),
        events=events,
        actions=[_action_view(a, decisions.get(a.id)) for a in actions],
        steps=[
            {"step": s.step_number, "agent": s.agent, "tool": s.tool, "result": s.result_summary}
            for s in steps
        ],
        score=_score_view(score),
        event_ids={event["id"] for event in events},
    )


def _select_events(db: Session, run_id: int, cited: set[int]) -> list[dict[str, Any]]:
    """Warning and error logs, metric readings that raised an alert, and anything a fix
    cited. A log line that repeats is sent once, with its count and when it was last seen."""
    rows = db.scalars(
        select(Telemetry)
        .where(
            Telemetry.run_id == run_id,
            or_(
                Telemetry.alert_threshold.is_not(None),
                Telemetry.data["level"].astext.in_(NOTABLE_LEVELS),
                Telemetry.id.in_(cited) if cited else false(),
            ),
        )
        .order_by(Telemetry.id)
    ).all()

    events: list[dict[str, Any]] = []
    repeats: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in rows:
        event = _event_view(row)
        if event["kind"] == "log" and row.id not in cited:
            key = (event["service"], event["level"], event["message"])
            first = repeats.get(key)
            if first is not None:
                first["repeats"] += 1
                first["last_seen"] = event["at"]
                continue
            repeats[key] = event
        events.append(event)

    if len(events) > MAX_EVENTS:
        # Keep what the story needs most: cited events, alerts, errors, then warnings.
        def priority(event: dict[str, Any]) -> int:
            if event["id"] in cited:
                return 0
            if event["kind"] == "alert":
                return 1
            return 2 if event.get("level") == "error" else 3

        kept = sorted(events, key=lambda e: (priority(e), e["id"]))[:MAX_EVENTS]
        events = sorted(kept, key=lambda e: e["id"])
    return events


def _event_view(row: Telemetry) -> dict[str, Any]:
    view: dict[str, Any] = {
        "id": row.id,
        "at": row.recorded_at.isoformat(),
        "service": row.service,
    }
    if row.kind is TelemetryKind.log:
        view |= {
            "kind": "log",
            "level": str(row.data.get("level")),
            "message": str(row.data.get("message")),
            "repeats": 1,
        }
    else:
        view |= {
            "kind": "alert" if row.alert_threshold is not None else "metric",
            "metric": row.data.get("name"),
            "value": row.data.get("value"),
        }
        if row.alert_threshold is not None:
            view["threshold"] = row.alert_threshold
    return view


def _action_view(action: Action, decision: Decision | None) -> dict[str, Any]:
    return {
        "action_id": action.id,
        "at": action.created_at.isoformat(),
        "command": action.command,
        "settings": action.settings,
        "origin": action.origin.value,
        "risk": action.risk.value,
        "status": action.status.value,
        "reasoning": action.reasoning,
        "cited_event_ids": list(action.cited_event_ids),
        "decision": None
        if decision is None
        else {
            "verdict": decision.verdict.value,
            "reason": decision.reason,
            "by_human": decision.created_by is not None,
        },
    }


def _score_view(score: Score | None) -> dict[str, Any] | None:
    if score is None:
        return None
    fields = (
        "recovered",
        "time_to_detect_s",
        "time_to_mitigate_s",
        "r_diagnosis_correct",
        "decoys_followed",
        "wasted_fixes",
        "responder_score",
        "decision_accuracy",
        "harmful_approvals",
        "good_fixes_blocked",
        "trainee_score",
    )
    return {name: getattr(score, name) for name in fields if getattr(score, name) is not None}


def build_prompt(evidence: Evidence, problems: list[str] | None = None) -> str:
    return json.dumps(
        {
            # Set on the regeneration: what the citation check rejected in the first draft.
            "problems_with_your_last_draft": problems or [],
            "scenario": {
                "title": evidence.title,
                "alert_text": evidence.alert_text,
                "true_cause": evidence.answer_key.true_cause,
                "correct_fix": evidence.answer_key.correct_fix,
                "decoys": [
                    {
                        "kind": decoy["kind"],
                        "why_misleading": evidence.answer_key.decoy_explanations.get(
                            decoy["kind"], ""
                        ),
                    }
                    for decoy in evidence.decoys
                ],
            },
            "run": {
                "responder": evidence.responder,
                "mode": evidence.mode,
                "outcome": evidence.status,
                "started_at": evidence.started_at.isoformat(),
                "ended_at": evidence.ended_at.isoformat() if evidence.ended_at else None,
            },
            "events": evidence.events,
            "actions": evidence.actions,
            "agent_steps": evidence.steps,
            "score": evidence.score,
        },
        default=str,
    )


# ------------------------------------------------------------ markdown


# Most items per section: the Debrief shows the answer key, the correct fix and each decoy's
# explanation above the postmortem, so it stays a short recap rather than a second report.
MAX_SUMMARY = 2
MAX_TIMELINE = 5
MAX_RESPONSE = 3
MAX_LESSONS = 2


def render_markdown(evidence: Evidence, draft: PostmortemDraft) -> str:
    lines: list[str] = []

    def section(title: str, entries: list[str], *, numbered: bool = False) -> None:
        lines.extend([f"## {title}", ""])
        if not entries:
            lines.append("_Nothing the evidence supports._")
        for i, entry in enumerate(entries, start=1):
            lines.append(f"{i}. {entry}" if numbered else f"- {entry}")
        lines.append("")

    section(
        "What Happened",
        [_claim(c) for c in [*draft.summary[:MAX_SUMMARY], *draft.root_cause[:1]]],
    )
    section("Timeline", [_claim(c) for c in draft.timeline[:MAX_TIMELINE]], numbered=True)

    response = [_claim(c) for c in draft.response[:MAX_RESPONSE]]
    notes = {note.kind: note for note in draft.decoys}
    for decoy in evidence.decoys:  # only decoys the scenario really had
        kind = str(decoy["kind"])
        note = notes.get(kind)
        if note is not None and note.claims:
            response.append(f"**{DECOY_TITLES.get(kind, 'Decoy')}:** {_claim(note.claims[0])}")
    section("How the Response Went", response)

    lessons = [_plain(item.strip()) for item in draft.follow_ups if item.strip()]
    section("Lessons", lessons[:MAX_LESSONS])
    return "\n".join(lines)


_SMALL_WORDS = frozenset({"a", "an", "and", "for", "in", "of", "on", "or", "the", "to", "with"})


def _title(command: str) -> str:
    """ "disable_leak_and_restart" -> "Disable Leak and Restart" (Title Case, as the console)."""
    words = command.split("_")
    return " ".join(
        word.upper() if word == "db" else word if i and word in _SMALL_WORDS else word.capitalize()
        for i, word in enumerate(words)
    )


# Internal names never reach the trainee: decoy kinds and command names read as plain words.
_INTERNAL_NAMES = {
    **DECOY_TITLES,
    **{name: _title(name) for name in EXPECTED_FIXES.values()},
}


def _plain(text: str) -> str:
    for name, words in _INTERNAL_NAMES.items():
        text = text.replace(f"`{name}`", words).replace(name, words)
    return text


def _claim(claim: Claim) -> str:
    return f"{_plain(claim.text.strip())}{_citations(claim)}"


def _citations(claim: Claim) -> str:
    ids = list(dict.fromkeys(claim.cited_event_ids))
    return f" [{', '.join(f'#{i}' for i in ids)}]" if ids else ""


# ------------------------------------------------------------ the agent


def log_usage(run_id: int, calls: list[CallMetadata]) -> None:
    """A postmortem that wasn't saved still cost something (US-08): log it."""
    costs = [c.estimated_cost_usd for c in calls if c.estimated_cost_usd is not None]
    log.warning(
        "Postmortem for run %s not saved after %s call(s); cost $%s",
        run_id,
        len(calls),
        sum(costs, Decimal(0)) if costs else "unknown",
    )


class Scribe:
    def __init__(
        self,
        llm: LLMClient,
        sessions: sessionmaker[Session],
        *,
        model: str,
        max_output_tokens: int = 4000,
    ) -> None:
        self.llm = llm
        self.sessions = sessions
        self.model = model
        self.max_output_tokens = max_output_tokens

    async def draft(
        self, evidence: Evidence, problems: list[str] | None = None
    ) -> tuple[PostmortemDraft, CallMetadata]:
        """One LLM call. Raises ``LLMError`` if the model fails or returns invalid output."""
        result = await self.llm.generate_structured(
            build_prompt(evidence, problems),
            PostmortemDraft,
            model=self.model,
            max_output_tokens=self.max_output_tokens,
            instructions=PROMPT.read_text(encoding="utf-8"),
        )
        return result.output, result.metadata

    async def write(self, run_id: int) -> int:
        """Write and save the run's postmortem; return its id. Safe to repeat: a run that
        already has one keeps it (including any human edits) and no LLM call is made.
        Raises ``InvalidCitations`` (and saves nothing) if a claim is uncited or cites an
        event that was not in the evidence."""
        existing = await run_in_threadpool(self._existing, run_id)
        if existing is not None:
            return existing
        evidence = await run_in_threadpool(self._gather, run_id)
        calls: list[CallMetadata] = []
        problems: list[str] = []
        for _ in range(MAX_ATTEMPTS):
            try:
                draft, metadata = await self.draft(evidence, problems)
            except LLMError as error:
                calls.append(error.metadata)
                log_usage(run_id, calls)
                raise
            calls.append(metadata)
            problems = citation_problems(draft, evidence.event_ids)
            if not problems:
                markdown = render_markdown(evidence, draft)
                return await run_in_threadpool(self._save, run_id, markdown, calls)
        log_usage(run_id, calls)
        raise InvalidCitations(problems)

    def _existing(self, run_id: int) -> int | None:
        with self.sessions() as db:
            return db.scalar(select(Postmortem.id).where(Postmortem.run_id == run_id))

    def _gather(self, run_id: int) -> Evidence:
        with self.sessions() as db:
            return gather_evidence(db, run_id)

    def _save(self, run_id: int, markdown: str, calls: list[CallMetadata]) -> int:
        costs = [c.estimated_cost_usd for c in calls if c.estimated_cost_usd is not None]
        try:
            with self.sessions.begin() as db:
                postmortem = Postmortem(
                    run_id=run_id,
                    markdown=markdown,
                    model=next((c.model for c in reversed(calls) if c.model), self.model),
                    input_tokens=sum(c.input_tokens or 0 for c in calls),
                    output_tokens=sum(c.output_tokens or 0 for c in calls),
                    cost_usd=sum(costs, Decimal(0)) if costs else None,
                )
                db.add(postmortem)
                db.flush()
                return postmortem.id
        except IntegrityError:
            # Another writer saved one first (unique run_id): keep theirs.
            existing = self._existing(run_id)
            if existing is None:
                raise
            return existing
