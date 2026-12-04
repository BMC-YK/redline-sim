"""Runbook bot (RL-31): fixed if-then rules over the target's real log lines, with no LLM.

Rules are checked in a fixed order, so the same run always gets the same result (NFR-07).
Error-level rules come first: D1 decoys only log warnings, so they cannot set those off.
F5 has no rule on purpose, so benchmarks show a fault the runbook cannot handle. The log
phrases are the target's (target-app/README.md, "Knob").
"""

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from app.bus.events import LogLevel, Service
from app.llm.agent_loop import StepRecorder
from app.llm.step_recorder import DatabaseStepRecorder
from app.responders.contracts import ResponderLimits, ResponderResult, ResponderTools
from app.responders.journal import StepJournal

DEPLOY_WINDOW = timedelta(seconds=60)  # F2: the error must follow a deploy within this
NO_MATCH = "no_match"  # the step's tool when every rule was checked and none applied
NO_MATCH_SUMMARY = "None of the runbook's rules match these symptoms. A human needs to take over."
MAX_PROPOSALS = 2  # one retry when the target call fails; a denial is never re-proposed


@dataclass(frozen=True)
class Clue:
    service: Service
    phrase: str
    level: LogLevel


@dataclass(frozen=True)
class Rule:
    fix: str
    diagnosis: str
    clues: tuple[Clue, ...]  # any one of them is enough
    after_deploy: bool = False  # also needs a deploy on the clue's service just before


RULES = (
    Rule(
        "revert_orders_db_config",
        "Orders' database connection pool is exhausted.",
        (Clue("orders", "QueuePool limit reached", "error"),),
    ),
    Rule(
        "rollback_deployment",
        "A storefront deploy broke its calls to orders.",
        (Clue("storefront", "error calling orders", "error"),),
        after_deploy=True,
    ),
    Rule(
        "enable_orders_timeout_fallback",
        "Inventory is slow, so orders times out waiting for it.",
        (
            Clue("orders", "timeout calling inventory", "error"),
            Clue("inventory", "slow response on", "warning"),  # not storefront: D3 logs that
        ),
    ),
    Rule(
        "disable_leak_and_restart",
        "Inventory is leaking memory and keeps crashing.",
        (Clue("inventory", "memory usage high", "warning"),),
    ),
)


class _OutOfCalls(Exception):
    pass


class _Budget:
    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.used = 0

    def spend(self) -> None:
        if self.used >= self.limit:
            raise _OutOfCalls
        self.used += 1


class RunbookResponder:
    def __init__(
        self,
        limits: ResponderLimits | None = None,
        recorder: StepRecorder | None = None,
        step_delay: float = 0.0,
    ) -> None:
        self.limits = limits or ResponderLimits()
        self.recorder = recorder or DatabaseStepRecorder()
        # A pause before each step, like an operator working down a checklist. Without it the
        # whole runbook lands in the Live Console within a second. The same every run (NFR-07).
        self.step_delay = step_delay

    @property
    def max_tool_calls(self) -> int:
        return self.limits.max_tool_calls

    async def respond(self, incident: str, tools: ResponderTools) -> ResponderResult:
        calls = _Budget(self.limits.max_tool_calls)
        journal = StepJournal(self.recorder, tools, "runbook")
        try:
            for rule in RULES:
                evidence = await self._match(rule, tools, calls, journal)
                if evidence:
                    await asyncio.sleep(self.step_delay)
                    await journal.record("model_returned", "rule", rule.diagnosis)
                    if not await self._propose(rule, evidence, tools, calls, journal):
                        # The diagnosis still stands; only sending the fix failed.
                        return ResponderResult(
                            rule.diagnosis, calls.used, (), "failed", "tool_error"
                        )
                    return ResponderResult(rule.diagnosis, calls.used, (), "finished")
        except _OutOfCalls:
            return ResponderResult(None, calls.used, (), "budget_exhausted", "tool_call_limit")
        except Exception:
            return ResponderResult(None, calls.used, (), "failed", "tool_error")
        # No rule matched (F5 on purpose). Say so, or the console just goes quiet until the run
        # ends unresolved and the trainee can't tell why.
        await asyncio.sleep(self.step_delay)
        await journal.record("model_returned", NO_MATCH, NO_MATCH_SUMMARY)
        return ResponderResult(None, calls.used, (), "finished")

    async def _match(
        self, rule: Rule, tools: ResponderTools, calls: _Budget, journal: StepJournal
    ) -> list[int]:
        """The ids of the log lines that set the rule off, or [] if it does not apply."""
        limit = self.limits.evidence_rows_per_read
        for clue in rule.clues:
            calls.spend()
            rows = await self._search(tools, journal, clue.phrase, clue.service, limit)
            hits = [row for row in rows if _level(row) == clue.level]
            if not hits:
                continue
            if not rule.after_deploy:
                return [hits[0]["id"]]
            calls.spend()
            deploys = await self._search(
                tools, journal, f"deploy: {clue.service}", clue.service, limit
            )
            for error in hits:
                for deploy in deploys:
                    if timedelta(0) <= _at(error) - _at(deploy) <= DEPLOY_WINDOW:
                        return [deploy["id"], error["id"]]
        return []

    async def _search(
        self,
        tools: ResponderTools,
        journal: StepJournal,
        phrase: str,
        service: Service,
        limit: int,
    ) -> Sequence[dict[str, Any]]:
        await asyncio.sleep(self.step_delay)
        await journal.record("tool_requested", "search_logs", f"query={phrase!r} service={service}")
        rows = await tools.search_logs(phrase, service=service, limit=limit)
        await journal.record("tool_returned", "search_logs", f"{len(rows)} events")
        return rows

    async def _propose(
        self,
        rule: Rule,
        evidence: Sequence[int],
        tools: ResponderTools,
        calls: _Budget,
        journal: StepJournal,
    ) -> bool:
        for _ in range(MAX_PROPOSALS):
            calls.spend()
            await asyncio.sleep(self.step_delay)
            await journal.record("tool_requested", "propose_fix", rule.fix)
            status = await tools.propose_fix(
                rule.fix, reasoning=rule.diagnosis, cited_event_ids=list(evidence)
            )
            await journal.record("tool_returned", "propose_fix", str(status))
            if status != "failed":  # pending, executed, denied: the Gate has it
                return True
        return False


def _level(row: dict[str, Any]) -> Any:
    return row.get("data", {}).get("level")


def _at(row: dict[str, Any]) -> datetime:
    return datetime.fromisoformat(str(row["recorded_at"]))
