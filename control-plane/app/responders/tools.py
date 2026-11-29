"""Send responder proposals through the Approval Gate."""

from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.commands.base import Command
from app.db.models import Action, ActionOrigin, Run, RunStatus, Telemetry
from app.gate.approval_gate import ApprovalGate


@dataclass
class ResponderTools:
    db: Session
    gate: ApprovalGate
    run_id: int

    def propose_fix(
        self, command: Command, reasoning: str, cited_event_ids: Sequence[int]
    ) -> Action | None:
        """Submit one fix per command and settings in an active simulation run."""
        run = self.db.get(Run, self.run_id, populate_existing=True, with_for_update=True)
        if run is None or run.status is not RunStatus.running:
            return None

        event_ids = set(cited_event_ids or ())
        if event_ids:
            matching_ids = set(
                self.db.scalars(
                    select(Telemetry.id).where(
                        Telemetry.run_id == self.run_id,
                        Telemetry.id.in_(event_ids),
                    )
                )
            )
            if matching_ids != event_ids:
                raise ValueError("Cited events must belong to the current run")

        prior_actions = self.db.scalars(
            select(Action.settings).where(
                Action.run_id == self.run_id,
                Action.origin == ActionOrigin.agent,
                Action.command == command.name,
            )
        )
        if any(settings == command.settings for settings in prior_actions):
            return None

        return self.gate.submit(
            self.db,
            self.run_id,
            command,
            ActionOrigin.agent,
            reasoning=reasoning,
            cited_event_ids=cited_event_ids,
        )
