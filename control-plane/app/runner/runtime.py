"""Compose the production Runner using the application-owned adapters."""

import asyncio
import logging
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from urllib.parse import urlsplit

from sqlalchemy import select

from app.config import (
    AI_RESPONDERS_ENABLED,
    LLM_ATTEMPT_TIMEOUT_SECONDS,
    LLM_MODEL_RATES,
    LLM_REASONING_EFFORT,
    LLM_TOTAL_TIMEOUT_SECONDS,
    RUNBOOK_STEP_SECONDS,
)
from app.db.models import Responder, Run, Telemetry
from app.db.session import SessionLocal
from app.gate.approval_gate import ApprovalGate
from app.llm.client import OpenAILLMClient, RetryPolicy
from app.referee.referee import JournalReferee
from app.responders.base import ResponderStrategy
from app.responders.budgets import ToolCallBudget
from app.responders.contracts import ResponderResult
from app.responders.multi_agent.team import TeamResponder
from app.responders.runbook import RunbookResponder
from app.responders.single_agent import SingleAgentResponder
from app.responders.tools import AsyncResponderTools, ResponderTools
from app.runner.runner import RunnerServices
from app.scribe.scribe import Scribe
from app.target.client import TargetConfig
from app.target.health_probe import TargetHealthProbe
from app.target.http_client import HttpTargetClient
from app.target.traffic import HttpTraffic

log = logging.getLogger(__name__)
EVIDENCE_WINDOW_SECONDS = 5.0
DEFAULT_MODEL = "gpt-4.1-mini"


def _valid_target_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        return (
            parsed.scheme in {"http", "https"}
            and bool(parsed.hostname)
            and parsed.port != 0
            and not any(character.isspace() for character in url)
            and parsed.username is None
            and not parsed.query
            and not parsed.fragment
        )
    except ValueError:
        return False


def incident_text(run_id: int) -> str:
    """What the responder is paged with: the scenario's alert text (the same words the trainee
    sees) and the run's first alert. Never the answer key."""
    with SessionLocal() as db:
        run = db.get(Run, run_id)
        page = run.spec.alert_text if run is not None else ""
        first = db.scalars(
            select(Telemetry)
            .where(Telemetry.run_id == run_id, Telemetry.alert_threshold.is_not(None))
            .order_by(Telemetry.recorded_at, Telemetry.id)
            .limit(1)
        ).first()
        if first is None:
            return page or "Investigate the active checkout incident."
        alert = (
            f"First alert: {first.service} {first.data.get('name')} = {first.data.get('value')} "
            f"(threshold {first.alert_threshold}) at {first.recorded_at.isoformat()}."
        )
        return f"{page} {alert}".strip()


def _bind_responder(
    strategy: ResponderStrategy, gate: ApprovalGate
) -> Callable[[int], Awaitable[ResponderResult]]:
    async def respond(run_id: int) -> ResponderResult:
        # Target services flush independently. Give diagnostic logs one window to arrive
        # after the first alert. The Runner can cancel this wait on Stop or timeout.
        await asyncio.sleep(EVIDENCE_WINDOW_SECONDS)
        incident = await asyncio.to_thread(incident_text, run_id)
        tools = AsyncResponderTools(ResponderTools(run_id, gate))
        return await strategy.respond(incident, tools)

    return respond


@asynccontextmanager
async def production_services() -> AsyncIterator[RunnerServices | None]:
    config = TargetConfig.from_env()
    if not config.admin_token.strip() or not os.environ.get("TELEMETRY_SERVICE_TOKEN", "").strip():
        log.info("Runner disabled because admin or telemetry authentication is not configured")
        yield None
        return
    if not all(
        _valid_target_url(url)
        for url in (
            config.storefront_url,
            config.orders_url,
            config.inventory_url,
            config.loadgen_url,
        )
    ):
        log.error("Runner disabled because a target endpoint is invalid")
        yield None
        return

    async with AsyncExitStack() as stack:
        target = HttpTargetClient(config)
        stack.callback(target.close)
        probe = TargetHealthProbe(config, writes_settled=target.writes_settled)
        stack.callback(probe.close)
        gate = ApprovalGate(target)
        runbook = RunbookResponder(step_delay=RUNBOOK_STEP_SECONDS)
        responders = {Responder.runbook: _bind_responder(runbook, gate)}
        budgets: dict[Responder, ToolCallBudget] = {Responder.runbook: runbook}
        postmortem: Callable[[int], Awaitable[object]] | None = None

        key = os.environ.get("OPENAI_API_KEY", "").strip()
        if key and AI_RESPONDERS_ENABLED:
            model = os.environ.get("OPENAI_RESPONDER_MODEL", "").strip() or DEFAULT_MODEL
            llm = OpenAILLMClient(
                api_key=key,
                rates=LLM_MODEL_RATES,
                retry=RetryPolicy(
                    attempt_timeout=LLM_ATTEMPT_TIMEOUT_SECONDS,
                    total_timeout=LLM_TOTAL_TIMEOUT_SECONDS,
                ),
                reasoning_effort=LLM_REASONING_EFFORT,
            )
            stack.push_async_callback(llm.aclose)
            single = SingleAgentResponder(llm, model=model, max_output_tokens=1024)
            team = TeamResponder(llm, model=model, recovered=probe.recovered)
            responders[Responder.single] = _bind_responder(single, gate)
            responders[Responder.multi] = _bind_responder(team, gate)
            budgets.update({Responder.single: single, Responder.multi: team})
            postmortem = Scribe(llm, SessionLocal, model=model).write

        # No auto-deny task: actions are denied when read past their 20 s deadline (RL-29).
        yield RunnerServices(
            gate,
            HttpTraffic(config),
            responders,
            JournalReferee(gate, probe),
            responder_budgets=budgets,
            postmortem=postmortem,
        )
