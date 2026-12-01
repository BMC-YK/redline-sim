"""D4 (misleading alert) lives in the control plane, not the target: while it is active for a
run, that run's alerts carry its message as their title.

Same guarantees as the target's injections: applying an operation id twice is a no-op, and
reverting an id that never arrived leaves a tombstone so a late apply is ignored. In-process
is enough: alerts are raised in this process, and a crash ends the run anyway.
"""

from __future__ import annotations

import threading

KEEP_TOMBSTONES = 500


def run_id_of(operation_id: str) -> int | None:
    """The run id inside a journal operation id, ``rl28:<run_id>:<sequence>:<op>``."""
    parts = operation_id.split(":")
    if len(parts) == 4 and parts[1].isdigit():
        return int(parts[1])
    return None


class DecoyRegistry:
    def __init__(self) -> None:
        self._lock = threading.Lock()  # the Runner calls in from a thread pool
        self._active: dict[str, tuple[int | None, str]] = {}
        self._tombstones: list[str] = []

    def apply(self, operation_id: str, message: str) -> None:
        with self._lock:
            if operation_id in self._tombstones or operation_id in self._active:
                return
            self._active[operation_id] = (run_id_of(operation_id), message)

    def revert(self, injection_id: str) -> bool:
        """True if it was active. Unknown ids are tombstoned."""
        with self._lock:
            if self._active.pop(injection_id, None) is not None:
                return True
            if injection_id not in self._tombstones:
                self._tombstones = [*self._tombstones, injection_id][-KEEP_TOMBSTONES:]
            return False

    def message_for(self, run_id: int) -> str | None:
        """The active D4 message for this run, if any (newest wins)."""
        with self._lock:
            found = [message for run, message in self._active.values() if run == run_id]
        return found[-1] if found else None

    def clear(self) -> None:
        with self._lock:
            self._active.clear()
            self._tombstones.clear()


# The one registry the target client writes and the alert detector reads.
DECOY_REGISTRY = DecoyRegistry()
