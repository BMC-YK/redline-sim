"""Validated, run-scoped proposals; only ResponderTools may contact the Gate."""

import asyncio
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.commands.remediations import REMEDIES
from app.db.models import ActionStatus
from app.gate.approval_gate import GateError
from app.llm.agent_loop import AgentTool
from app.responders.handoff import Attempt, InvestigationHandoff
from app.responders.tools import ResponderTools


class ProposalArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    cause_index: int = Field(ge=0)
    command: Literal[
        "revert_orders_db_config",
        "rollback_deployment",
        "disable_leak_and_restart",
        "enable_orders_timeout_fallback",
        "restart_redis",
    ]
    risk: Literal["low", "high"]
    cited_event_ids: tuple[int, ...] = Field(min_length=1)
    reasoning: str = Field(min_length=1, max_length=4000)


class ProposalResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    cause_index: int
    command: str
    settings: dict[str, Any]
    risk: Literal["low", "high"]
    cited_event_ids: tuple[int, ...]
    reasoning: str
    action_id: int | None
    gate_status: ActionStatus | None
    outcome: Literal["submitted", "blocked", "unknown"]
    error: str | None


class ProposalSession:
    def __init__(
        self,
        tools: ResponderTools,
        handoff: InvestigationHandoff,
        ruled_out: Mapping[str, Attempt] | None = None,
    ) -> None:
        self.tools = tools
        self.handoff = handoff
        self.ruled_out = dict(ruled_out or {})
        self.proposals: list[ProposalResult] = []
        # Causes covered by an earlier proposal of the same fix (cause index -> action id).
        self.shared: dict[int, int | None] = {}

    def tool(self) -> AgentTool:
        return AgentTool(
            "propose_action",
            "Submit a cited fix to the Approval Gate; never approve it",
            ProposalArguments,
            self.execute,
        )

    async def execute(self, arguments: BaseModel) -> dict[str, Any]:
        args = ProposalArguments.model_validate(arguments)
        remedies = {r.command.name: r for r in REMEDIES}
        remedy = remedies[args.command]
        error = None
        if args.command in self.ruled_out:
            tried = self.ruled_out[args.command]
            error = f"Already tried this run ({tried['outcome']}); propose a different fix"
        elif args.cause_index >= len(self.handoff.root_causes):
            error = "Unknown root cause"
        elif args.risk != remedy.command.risk.value:
            error = "Risk label must match the command catalog"
        else:
            cause = self.handoff.root_causes[args.cause_index]
            if not set(cause.affected_services).intersection(remedy.services):
                error = "Command does not address this cause's services"
            elif not set(args.cited_event_ids) <= (
                set(cause.evidence_ids) & set(self.handoff.evidence_ids)
            ):
                error = "Citations must support the selected investigation cause"
        if any(p.cause_index == args.cause_index for p in self.proposals):
            return {"error": "A proposal was already attempted for this cause; do not retry"}
        if error is None:
            # Fixes take no settings, so the same command is the same fix: submit it once.
            same = next(
                (p for p in self.proposals if p.command == args.command and p.outcome != "blocked"),
                None,
            )
            if same is not None:
                self.shared[args.cause_index] = same.action_id
                return {
                    "status": "already_proposed",
                    "action_id": same.action_id,
                    "detail": "Already proposed for another cause; it covers this one too.",
                }
        proposal = ProposalResult(
            cause_index=args.cause_index,
            command=args.command,
            settings={},
            risk=remedy.command.risk.value,
            cited_event_ids=args.cited_event_ids,
            reasoning=args.reasoning,
            action_id=None,
            gate_status=None,
            outcome="blocked" if error else "unknown",
            error=error or "Submission in progress or outcome unknown; reconcile before retrying",
        )
        index = len(self.proposals)
        self.proposals.append(proposal)
        if error:
            return proposal.model_dump(mode="json")
        try:
            result = await asyncio.to_thread(
                self.tools.propose_action,
                remedy.command(),
                reasoning=args.reasoning,
                cited_event_ids=args.cited_event_ids,
            )
            if (
                result["command"] != args.command
                or result["risk"] != args.risk
                or type(result["id"]) is not int
                or result["id"] <= 0
            ):
                raise ValueError("Unexpected gate response")
            proposal = proposal.model_copy(
                update={
                    "action_id": result["id"],
                    "gate_status": ActionStatus(result["status"]),
                    "outcome": "submitted",
                    "error": None,
                }
            )
        except GateError:
            proposal = proposal.model_copy(
                update={"outcome": "blocked", "error": "Approval Gate rejected proposal"}
            )
        except Exception:
            proposal = proposal.model_copy(
                update={
                    "error": "Proposal outcome unknown; reconcile saved actions before retrying",
                }
            )
        self.proposals[index] = proposal
        return proposal.model_dump(mode="json")
