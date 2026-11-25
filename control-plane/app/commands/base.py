"""Command pattern: every change to the target app is one Command object.

A Command only describes the change (name, risk, settings) and how to apply
it. It never decides whether it may run: that is the Approval Gate's job.
Who proposed it (system or agent) is not part of the Command either; the
caller tells the Gate when submitting it.
"""

from abc import ABC
from typing import Any, ClassVar

from app.db.models import ActionRisk
from app.target.client import TargetClient


class UnknownCommandError(Exception):
    """No Command subclass is registered under this name."""


class Command(ABC):
    # Every subclass registers itself here by name, so a command saved in the
    # actions table can be rebuilt later (e.g. when a pending action is approved).
    registry: ClassVar[dict[str, type["Command"]]] = {}

    name: ClassVar[str]  # what the target's admin API calls it, e.g. "restart_service"
    risk: ClassVar[ActionRisk]
    reversible: ClassVar[bool] = False  # True if undo() is implemented

    def __init__(self, **settings: Any) -> None:
        self.settings: dict[str, Any] = settings

    def execute(self, target: TargetClient, idempotency_key: str | None = None) -> None:
        """Apply the change. Raises TargetError if the target fails.

        The target applies a given idempotency_key at most once (see TargetClient).
        """
        target.send(self.name, self.settings, idempotency_key=idempotency_key)

    def undo(self, target: TargetClient) -> None:
        """Reverse the change, for commands that can be reversed."""
        raise NotImplementedError(f"{self.name} cannot be undone")

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        # Catch a missing name/risk when the class is defined, not when it runs.
        for attr in ("name", "risk"):
            if not hasattr(cls, attr):
                raise TypeError(f"{cls.__name__} must define class attribute {attr!r}")
        Command.registry[cls.name] = cls

    @classmethod
    def from_saved(cls, name: str, settings: dict[str, Any]) -> "Command":
        """Rebuild a command from what was stored in the actions table."""
        try:
            command_cls = Command.registry[name]
        except KeyError:
            raise UnknownCommandError(name) from None
        return command_cls(**settings)

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.settings})"
