"""The Scribe: writes a run's postmortem once the drill is over.

It reads the run's evidence (telemetry, proposed fixes and decisions, the responder's steps,
the score and the answer key), asks the LLM for claims that each cite telemetry event ids,
renders them as markdown with a section on the decoys, and saves the result to
``postmortems``. Claims use the same shape as ``citation_verifier.PostmortemClaim``
(``text`` and ``cited_event_ids``), so the citation check (RL-63) can wrap ``draft``.
"""

import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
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
from app.llm.client import LLMClient
from app.scenarios.spec import AnswerKey

PROMPT = Path(__file__).with_name("prompts") / "scribe.md"
MAX_EVENTS = 200  # distinct events sent to the LLM; repeats of a log line are collapsed
MAX_STEPS = 100
NOTABLE_LEVELS = ("warning", "error")

DECOY_TITLES = {
    "d1_noisy_warnings": "Noisy warnings",
    "d2_innocent_deploy": "Innocent deploy",
    "d3_slow_side_endpoint": "Slow side endpoint",
    "d4_misleading_alert": "Misleading alert",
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


def build_prompt(evidence: Evidence) -> str:
    return json.dumps(
        {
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


def render_markdown(evidence: Evidence, draft: PostmortemDraft) -> str:
    lines = [
        f"# Postmortem: {evidence.title}",
        "",
        f"Run {evidence.run_id} · responder: {evidence.responder} · mode: {evidence.mode} "
        f"· outcome: {evidence.status.replace('_', ' ')}",
        "",
    ]

    def section(title: str, claims: list[Claim], *, numbered: bool = False) -> None:
        lines.extend([f"## {title}", ""])
        if not claims:
            lines.append("_No supported findings._")
        for i, claim in enumerate(claims, start=1):
            bullet = f"{i}." if numbered else "-"
            lines.append(f"{bullet} {claim.text.strip()}{_citations(claim)}")
        lines.append("")

    section("Summary", draft.summary)
    section("Timeline", draft.timeline, numbered=True)
    section("Root cause", draft.root_cause)
    lines.extend([f"**Correct fix:** `{evidence.answer_key.correct_fix}`", ""])
    section("Response", draft.response)

    lines.extend(["## Decoys", ""])
    if not evidence.decoys:
        lines.extend(["This scenario had no decoys.", ""])
    notes = {note.kind: note for note in draft.decoys}
    for decoy in evidence.decoys:
        kind = str(decoy["kind"])
        lines.extend([f"### {DECOY_TITLES.get(kind, kind)} (`{kind}`)", ""])
        explanation = evidence.answer_key.decoy_explanations.get(kind)
        if explanation:
            lines.extend([f"**Why it was a red herring:** {explanation}", ""])
        note = notes.get(kind)
        if note is None or not note.claims:
            lines.append("_No telemetry from this run shows the decoy._")
        else:
            lines.extend(f"- {claim.text.strip()}{_citations(claim)}" for claim in note.claims)
        lines.append("")

    lines.extend(["## Follow-ups", ""])
    follow_ups = [item.strip() for item in draft.follow_ups if item.strip()]
    if follow_ups:
        lines.extend(f"- {item}" for item in follow_ups)
    else:
        lines.append("_None._")
    lines.append("")
    return "\n".join(lines)


def _citations(claim: Claim) -> str:
    ids = list(dict.fromkeys(claim.cited_event_ids))
    return f" [{', '.join(f'#{i}' for i in ids)}]" if ids else ""


# ------------------------------------------------------------ the agent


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

    async def draft(self, evidence: Evidence) -> PostmortemDraft:
        """One LLM call. Raises ``LLMError`` if the model fails or returns invalid output."""
        result = await self.llm.generate_structured(
            build_prompt(evidence),
            PostmortemDraft,
            model=self.model,
            max_output_tokens=self.max_output_tokens,
            instructions=PROMPT.read_text(encoding="utf-8"),
        )
        return result.output

    async def write(self, run_id: int) -> int:
        """Write and save the run's postmortem; return its id. Safe to repeat: a run that
        already has one keeps it (including any human edits) and no LLM call is made.
        Raises ``InvalidCitations`` (and saves nothing) if a claim is uncited or cites an
        event that was not in the evidence."""
        existing = await run_in_threadpool(self._existing, run_id)
        if existing is not None:
            return existing
        evidence = await run_in_threadpool(self._gather, run_id)
        draft = await self.draft(evidence)
        problems = citation_problems(draft, evidence.event_ids)
        if problems:
            raise InvalidCitations(problems)
        return await run_in_threadpool(self._save, run_id, render_markdown(evidence, draft))

    def _existing(self, run_id: int) -> int | None:
        with self.sessions() as db:
            return db.scalar(select(Postmortem.id).where(Postmortem.run_id == run_id))

    def _gather(self, run_id: int) -> Evidence:
        with self.sessions() as db:
            return gather_evidence(db, run_id)

    def _save(self, run_id: int, markdown: str) -> int:
        try:
            with self.sessions.begin() as db:
                postmortem = Postmortem(run_id=run_id, markdown=markdown)
                db.add(postmortem)
                db.flush()
                return postmortem.id
        except IntegrityError:
            # Another writer saved one first (unique run_id): keep theirs.
            existing = self._existing(run_id)
            if existing is None:
                raise
            return existing
