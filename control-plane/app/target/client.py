"""How the control plane talks to the target app's admin API.

Only the Approval Gate holds a TargetClient. Commands receive it as an
argument to execute(), so nothing else can reach the target directly.
"""

from typing import Any, Protocol


class TargetError(Exception):
    """The target app rejected a command or could not be reached."""


class TargetClient(Protocol):
    def send(self, command: str, settings: dict[str, Any]) -> None:
        """Run one command on the target. Raises TargetError on failure."""
        ...
