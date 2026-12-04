"""F3 (crash loop), simulated: Inventory "crashes" without the process ever going down.

A real out-of-memory kill took Inventory offline for about 7 s of every ~14 s on the target VM
(a cold boot there is about 6.6 s). While it was down, its telemetry stopped, so the Live
Console stalled, and every control-plane call (the fix, the cleanup) failed if it landed
during a boot. The timing also depended on the VM's load, so runs didn't repeat (NFR-07).

Here the leak is a counter added to the memory the service reports. Reaching the limit plays
the crash: the leak is freed, an error line says the process was killed, shopper requests get
a fast 503 for ``restart_s``, and then the service logs that it is ready again, as a real boot
does. ``disable_leak_and_restart`` plays the same restart. The admin API and telemetry never
stop, so fixes and cleanup always reach the service.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable

RESTART_S = 5.0  # how long a simulated restart keeps shopper requests out

logger = logging.getLogger("inventory")  # the service's own log: sent with its telemetry


class CrashLoop:
    def __init__(
        self,
        limit_mb: float,
        restart_s: float = RESTART_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.limit_mb = limit_mb
        self.restart_s = restart_s
        self.clock = clock
        self.leaked_mb = 0.0
        self._down_until = float("-inf")
        self._announce = False  # log "inventory ready" once the restart is over
        # restart() also runs from the admin API's background task, in a worker thread.
        self._lock = threading.Lock()

    def down(self) -> bool:
        """True while a simulated restart is in progress."""
        with self._lock:
            if self.clock() < self._down_until:
                return True
            if self._announce:
                self._announce = False
                logger.info("inventory ready")
            return False

    def leak(self, kib: int, resident_mb: float) -> bool:
        """Leak on one request. True if that pushed the service over its limit (it crashed)."""
        with self._lock:
            self.leaked_mb += kib / 1024
            used = resident_mb + self.leaked_mb
            if used < self.limit_mb:
                return False
        logger.error(
            f"out of memory: {used:.0f} MB of {self.limit_mb:.0f} MB; process killed, restarting"
        )
        self.restart()
        return True

    def restart(self) -> None:
        """A fresh process: the leaked memory is gone, and requests wait out the boot."""
        with self._lock:
            self.leaked_mb = 0.0
            self._down_until = self.clock() + self.restart_s
            self._announce = True

    def free(self) -> None:
        """The leak is off (fixed or reverted): its memory is released."""
        with self._lock:
            self.leaked_mb = 0.0
