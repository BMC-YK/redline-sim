"""In-memory TargetClient for tests: records commands instead of sending them."""

from typing import Any

from app.target.client import TargetError


class FakeTargetClient:
    def __init__(self) -> None:
        self.received: list[tuple[str, dict[str, Any]]] = []
        self.fail_with: TargetError | None = None  # set this to make the next sends fail

    def send(self, command: str, settings: dict[str, Any]) -> None:
        if self.fail_with is not None:
            raise self.fail_with
        self.received.append((command, dict(settings)))

    @property
    def commands(self) -> list[str]:
        """Just the names of the commands received, in order."""
        return [name for name, _ in self.received]
