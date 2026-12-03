"""Compose the production Runner using the application-owned adapters."""

import asyncio
import logging
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from urllib.parse import urlsplit

from app.db.models import Responder
from app.db.session import SessionLocal
from app.gate.approval_gate import ApprovalGate, auto_deny_loop
from app.llm.client import OpenAILLMClient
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


def _bind_responder(
    strategy: ResponderStrategy, gate: ApprovalGate
) -> Callable[[int], Awaitable[ResponderResult]]:
    async def respond(run_id: int) -> ResponderResult:
        # Target services flush independently. Give diagnostic logs one window to arrive
        # after the first alert. The Runner can cancel this wait on Stop or timeout.
        await asyncio.sleep(EVIDENCE_WINDOW_SECONDS)
        tools = AsyncResponderTools(ResponderTools(run_id, gate))
        return await strategy.respond("Investigate the active checkout incident.", tools)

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
        runbook = RunbookResponder()
        responders = {Responder.runbook: _bind_responder(runbook, gate)}
        budgets: dict[Responder, ToolCallBudget] = {Responder.runbook: runbook}
        postmortem: Callable[[int], Awaitable[object]] | None = None

        key = os.environ.get("OPENAI_API_KEY", "").strip()
        if key:
            model = os.environ.get("OPENAI_RESPONDER_MODEL", "").strip() or DEFAULT_MODEL
            llm = OpenAILLMClient(api_key=key)
            stack.push_async_callback(llm.aclose)
            single = SingleAgentResponder(llm, model=model, max_output_tokens=1024)
            team = TeamResponder(llm, model=model, recovered=probe.recovered)
            responders[Responder.single] = _bind_responder(single, gate)
            responders[Responder.multi] = _bind_responder(team, gate)
            budgets.update({Responder.single: single, Responder.multi: team})
            postmortem = Scribe(llm, SessionLocal, model=model).write

        expirations = asyncio.create_task(auto_deny_loop(gate, SessionLocal))
        try:
            yield RunnerServices(
                gate,
                HttpTraffic(config),
                responders,
                JournalReferee(gate, probe),
                responder_budgets=budgets,
                postmortem=postmortem,
            )
        finally:
            expirations.cancel()
            with suppress(asyncio.CancelledError):
                await expirations
