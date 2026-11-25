"""In-memory TargetClient for tests: records commands instead of sending them."""

from typing import Any

from app.target.client import TargetError


class FakeTargetClient:
    def __init__(self) -> None:
        self.received: list[tuple[str, dict[str, Any]]] = []  # commands actually applied
        self.attempts = 0  # every send() call, including repeats and failures
        self.fail_with: TargetError | None = None  # set this to make the next sends fail
        self._applied_keys: set[str] = set()

    def send(
        self, command: str, settings: dict[str, Any], idempotency_key: str | None = None
    ) -> None:
        self.attempts += 1
        if self.fail_with is not None:
            raise self.fail_with
        if idempotency_key is not None:
            if idempotency_key in self._applied_keys:
                return  # already applied: acknowledge without applying again
            self._applied_keys.add(idempotency_key)
        self.received.append((command, dict(settings)))

    @property
    def commands(self) -> list[str]:
        """Just the names of the commands received, in order."""
        return [name for name, _ in self.received]
