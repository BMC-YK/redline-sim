"""Run-wide tool budgets shared by execution and progress reporting."""

from typing import Protocol

from app.db.models import Responder
from app.responders.contracts import ResponderLimits

MAX_CYCLES = 3
TOOL_CALLS = {"first_responder": 2, "investigator": 5, "remediator": 3}


class ToolCallBudget(Protocol):
    @property
    def max_tool_calls(self) -> int | None: ...


def team_tool_calls_cap() -> int:
    return TOOL_CALLS["first_responder"] + MAX_CYCLES * (
        TOOL_CALLS["investigator"] + TOOL_CALLS["remediator"]
    )


def default_tool_calls_cap(responder: Responder) -> int:
    if responder is Responder.multi:
        return team_tool_calls_cap()
    return ResponderLimits().max_tool_calls
