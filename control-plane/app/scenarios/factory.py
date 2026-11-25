"""Build gate-compatible commands without applying changes to the target."""

from app.commands.base import Command
from app.db.models import ActionRisk
from app.scenarios.spec import ScenarioDefinition


class InjectFault(Command):
    name = "inject_fault"
    risk = ActionRisk.high


class InjectDecoy(Command):
    name = "inject_decoy"
    risk = ActionRisk.high


def build_commands(spec: ScenarioDefinition) -> list[Command]:
    """Return the fault first, followed by decoys in definition order."""
    return [
        InjectFault(**spec.fault.model_dump(mode="json")),
        *(InjectDecoy(**decoy.model_dump(mode="json")) for decoy in spec.decoys),
    ]
