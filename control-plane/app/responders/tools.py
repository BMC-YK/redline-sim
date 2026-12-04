"""Run-scoped evidence reads and action proposals for responders."""

import asyncio
import re
from collections import Counter
from collections.abc import Sequence
from typing import Annotated, Any, Literal

from pydantic import Field, validate_call
from sqlalchemy import or_, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.sql.elements import ColumnElement

from app.bus.events import LogLevel, MetricName, Service, TelemetryEvent
from app.commands.base import Command
from app.commands.remediations import REMEDIATION_COMMANDS
from app.db.models import Action, ActionOrigin, Telemetry, TelemetryKind
from app.db.session import SessionLocal
from app.gate.approval_gate import ApprovalGate

Limit = Annotated[int, Field(strict=True, ge=1, le=500)]
DEPLOY_PREFIX = "deploy: "
# "phrase": the whole query must appear in the line (the runbook's exact clues).
# "any": a line matches if it contains any of the query's words. AI agents write queries like
# "checkout error OR exception", which as a phrase matches nothing, so they search this way.
LogMatch = Literal["phrase", "any"]
MAX_SEARCH_TERMS = 8
SEARCH_OPERATORS = frozenset({"or", "and", "not"})


def search_terms(query: str) -> list[str]:
    """The words a query looks for: no search operators or one- and two-letter words."""
    terms: list[str] = []
    for word in re.findall(r"[\w./:-]+", query.lower()):
        word = word.strip("./:-")
        if len(word) >= 3 and word not in SEARCH_OPERATORS and word not in terms:
            terms.append(word)
    return terms[:MAX_SEARCH_TERMS]


# The overview reads a run's whole history; a 5-minute run is a few thousand rows.
OVERVIEW_ROWS = 20_000
TOP_MESSAGES = 3


def _event(row: Telemetry) -> dict[str, Any]:
    return TelemetryEvent.model_validate(
        {
            "id": row.id,
            "run_id": row.run_id,
            "service": row.service,
            "recorded_at": row.recorded_at,
            "data": {**row.data, "kind": row.kind.value},
        }
    ).model_dump(mode="json")


class ResponderTools:
    def __init__(
        self,
        run_id: int,
        gate: ApprovalGate,
        sessions: sessionmaker[Session] = SessionLocal,
    ) -> None:
        self.run_id = run_id
        self.gate = gate
        self.sessions = sessions

    @validate_call
    def search_logs(
        self,
        query: str = "",
        *,
        service: Service | None = None,
        level: LogLevel | None = None,
        limit: Limit = 100,
        match: LogMatch = "phrase",
    ) -> list[dict[str, Any]]:
        message = Telemetry.data["message"].astext
        filters: list[ColumnElement[bool]] = []
        terms = search_terms(query) if match == "any" else []
        if terms:
            filters.append(or_(*(message.icontains(term, autoescape=True) for term in terms)))
        elif match == "phrase":
            filters.append(message.icontains(query, autoescape=True))
        if level is not None:
            filters.append(Telemetry.data["level"].astext == level)
        return self._read(TelemetryKind.log, service, limit, *filters)

    @validate_call
    def read_metrics(
        self,
        name: MetricName | None = None,
        *,
        service: Service | None = None,
        limit: Limit = 100,
    ) -> list[dict[str, Any]]:
        filters = [] if name is None else [Telemetry.data["name"].astext == name]
        return self._read(TelemetryKind.metric, service, limit, *filters)

    @validate_call
    def list_deploys(
        self, *, service: Service | None = None, limit: Limit = 100
    ) -> list[dict[str, Any]]:
        """Deploy log lines. The target logs ``deploy: <service> version <version>``
        (target-app/README.md); a log with a ``deploy`` context counts too."""
        return self._read(
            TelemetryKind.log,
            service,
            limit,
            or_(
                Telemetry.data["message"].astext.startswith(DEPLOY_PREFIX, autoescape=True),
                Telemetry.data["context"]["kind"].astext == "deploy",
            ),
        )

    def _read(
        self,
        kind: TelemetryKind,
        service: Service | None,
        limit: int,
        *filters: ColumnElement[bool],
    ) -> list[dict[str, Any]]:
        query = select(Telemetry).where(
            Telemetry.run_id == self.run_id, Telemetry.kind == kind, *filters
        )
        if service is not None:
            query = query.where(Telemetry.service == service)
        query = query.order_by(Telemetry.recorded_at.desc(), Telemetry.id.desc()).limit(limit)
        with self.sessions() as db:
            return [_event(row) for row in db.scalars(query)]

    @validate_call
    def service_overview(self, *, service: Service | None = None) -> dict[str, Any]:
        """Each service at a glance, from this run's saved telemetry: every metric's first,
        lowest, highest and latest value against its alert threshold, how often it fell
        sharply (a restart), log counts by level, and its most repeated errors and warnings.
        ``events`` holds the rows behind those numbers, so they can be cited."""
        query = select(Telemetry).where(
            Telemetry.run_id == self.run_id,
            Telemetry.kind.in_((TelemetryKind.metric, TelemetryKind.log)),
        )
        if service is not None:
            query = query.where(Telemetry.service == service)
        query = query.order_by(Telemetry.recorded_at, Telemetry.id).limit(OVERVIEW_ROWS)
        with self.sessions() as db:
            rows = list(db.scalars(query))
        services: dict[str, dict[str, Any]] = {}
        metrics: dict[tuple[str, str], dict[str, Any]] = {}
        messages: dict[str, Counter[tuple[str, str]]] = {}
        latest_message: dict[tuple[str, str, str], Telemetry] = {}
        by_id = {row.id: row for row in rows}
        for row in rows:
            summary = services.setdefault(
                row.service, {"service": row.service, "metrics": [], "logs": {}}
            )
            if row.kind is TelemetryKind.metric:
                name, value = row.data.get("name"), row.data.get("value")
                if not isinstance(name, str) or not isinstance(value, int | float):
                    continue
                metric = metrics.get((row.service, name))
                if metric is None:
                    metric = metrics[(row.service, name)] = {
                        "name": name,
                        "first": value,
                        "min": value,
                        "max": value,
                        "latest": value,
                        "threshold": None,
                        "samples": 0,
                        "above_threshold": 0,
                        "sharp_drops": 0,
                        "peak_id": row.id,
                        "latest_id": row.id,
                    }
                    summary["metrics"].append(metric)
                elif value < metric["latest"] / 2:
                    metric["sharp_drops"] += 1
                if value > metric["max"]:
                    metric["peak_id"] = row.id
                metric["min"] = min(metric["min"], value)
                metric["max"] = max(metric["max"], value)
                metric["latest"], metric["latest_id"] = value, row.id
                metric["samples"] += 1
                if row.alert_threshold is not None:
                    metric["threshold"] = row.alert_threshold
                    metric["above_threshold"] += value > row.alert_threshold
            else:
                level = str(row.data.get("level", "info"))
                summary["logs"][level] = summary["logs"].get(level, 0) + 1
                if level in ("error", "warning"):
                    message = str(row.data.get("message", ""))
                    messages.setdefault(row.service, Counter())[(level, message)] += 1
                    latest_message[(row.service, level, message)] = row
        cited: set[int] = set()
        for summary in services.values():
            for metric in summary["metrics"]:
                for key in ("first", "min", "max", "latest"):
                    metric[key] = round(metric[key], 2)
                cited |= {metric["peak_id"], metric["latest_id"]}
            top = messages.get(summary["service"], Counter()).most_common(TOP_MESSAGES)
            summary["top_messages"] = []
            for (level, message), count in top:
                latest = latest_message[(summary["service"], level, message)]
                summary["top_messages"].append(
                    {"level": level, "message": message, "count": count, "latest_id": latest.id}
                )
                cited.add(latest.id)
        return {
            "services": sorted(services.values(), key=lambda s: str(s["service"])),
            "events": [_event(by_id[event_id]) for event_id in sorted(cited)],
        }

    def propose_action(
        self,
        command: Command,
        *,
        reasoning: str | None = None,
        cited_event_ids: Sequence[int] = (),
    ) -> dict[str, Any]:
        if type(command) not in REMEDIATION_COMMANDS:
            raise ValueError("Responders may only propose remediation commands")
        with self.sessions.begin() as db:
            if cited_event_ids:
                found = set(
                    db.scalars(
                        select(Telemetry.id).where(
                            Telemetry.run_id == self.run_id, Telemetry.id.in_(cited_event_ids)
                        )
                    )
                )
                if found != set(cited_event_ids):
                    raise ValueError("Citations must refer to telemetry from this run")
            action = self.gate.submit(
                db,
                self.run_id,
                command,
                ActionOrigin.agent,
                reasoning=reasoning,
                cited_event_ids=cited_event_ids,
            )
            result = {
                "id": action.id,
                "command": action.command,
                "risk": action.risk.value,
                "status": action.status.value,
            }
        return result

    def proposal_outcome(self, action_id: int) -> dict[str, Any]:
        """Where one of this run's proposals stands: its status and, once a human or the
        timeout decided it, the verdict and the trainee's reason (FR-30). A proposal past its
        20 s deadline is denied here, so the waiting agents see the timeout."""
        with self.sessions.begin() as db:
            action = db.get(Action, action_id, with_for_update=True)
            if action is None or action.run_id != self.run_id:
                raise ValueError("Unknown action for this run")
            self.gate.expire_if_overdue(db, action)
            db.flush()
            db.refresh(action)
            decision = action.decision
            return {
                "status": action.status.value,
                "verdict": decision.verdict.value if decision else None,
                "reason": decision.reason if decision else None,
            }


class AsyncResponderTools:
    """``contracts.ResponderTools`` (what responder strategies use) over ResponderTools.

    Each call runs in a worker thread, so database reads never block the event loop.
    ``propose_fix`` takes a remediation's name and proposes it with no settings, which is
    what the Referee can grade (``rollback_deployment`` then targets the storefront).
    """

    def __init__(self, tools: ResponderTools) -> None:
        self.tools = tools

    async def search_logs(
        self,
        query: str,
        *,
        service: Service | None,
        limit: int,
        level: LogLevel | None = None,
        match: LogMatch = "phrase",
    ) -> Sequence[dict[str, Any]]:
        return await asyncio.to_thread(
            self.tools.search_logs, query, service=service, level=level, limit=limit, match=match
        )

    async def read_metrics(
        self, name: MetricName | None, *, service: Service | None, limit: int
    ) -> Sequence[dict[str, Any]]:
        return await asyncio.to_thread(self.tools.read_metrics, name, service=service, limit=limit)

    async def list_deploys(
        self, *, service: Service | None, limit: int
    ) -> Sequence[dict[str, Any]]:
        return await asyncio.to_thread(self.tools.list_deploys, service=service, limit=limit)

    async def propose_fix(
        self, name: str, *, reasoning: str, cited_event_ids: Sequence[int]
    ) -> str:
        command_type = next((c for c in REMEDIATION_COMMANDS if c.name == name), None)
        if command_type is None:
            raise ValueError(f"{name!r} is not a remediation command")
        result = await asyncio.to_thread(
            self.tools.propose_action,
            command_type(),
            reasoning=reasoning,
            cited_event_ids=cited_event_ids,
        )
        return str(result["status"])
