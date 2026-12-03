"""The one Responder interface (FR-06): a Strategy the Runner picks per run.

Every responder (runbook, single agent, multi-agent) gets the incident text and the run's
tools, investigates with the read tools, proposes fixes through ``propose_fix`` (which goes
through the Approval Gate), and returns its diagnosis and usage.
"""

from typing import Protocol

from app.responders.contracts import ResponderResult, ResponderTools


class ResponderStrategy(Protocol):
    async def respond(self, incident: str, tools: ResponderTools) -> ResponderResult: ...
