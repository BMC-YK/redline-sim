"""Shared interface for the runbook, single-agent, and multi-agent responders."""

from typing import Any, Protocol

from app.bus.events import Event
from app.responders.tools import ResponderTools


class Responder(Protocol):
    def respond(self, event: Event, tools: ResponderTools) -> dict[str, Any] | None:
        """Inspect an event and return the proposed action, if any."""
        ...
