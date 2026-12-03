"""The Referee's HealthProbe over HTTP: every target service, through its admin API.

- ``recovered`` (before cleanup): every service is up and no fault is still in effect, i.e.
  the responder's fix neutralized it. Decoys never affect health, so they are ignored.
- ``quiescent`` (cleanup): no target write is in flight, and none whose answer never came
  can still land (``HttpTargetClient.writes_settled``).
- ``baseline`` (after cleanup, US-16, FR-23): every service is up, with no injections or fixes
  left, on the baseline version. The Referee stores the report for the debrief.

Each service is read with ``GET /health`` and ``GET /admin/state`` (target-app/README.md).
Every check retries until it passes or ``window_s`` runs out, because a service can take a
moment to settle (inventory restarts after ``disable_leak_and_restart``).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx2 as httpx

from app.faults import FAULT_INJECTORS
from app.referee.health_probe import HealthReport, ServiceHealth
from app.target.client import TargetConfig

BASELINE_VERSION = "v1.0.0"
# Fits the Runner's 30 s cleanup together with Traffic.stop and the reverts in the common case.
PROBE_WINDOW_S = 5.0
REQUEST_TIMEOUT_S = 3.0
RETRY_S = 1.0

Reading = tuple[dict[str, Any], dict[str, Any]] | None  # (/health, /admin/state), None if down


class TargetHealthProbe:
    def __init__(
        self,
        config: TargetConfig,
        *,
        writes_settled: Callable[[], bool],
        transport: httpx.BaseTransport | None = None,
        window_s: float = PROBE_WINDOW_S,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.window_s = window_s
        self._writes_settled = writes_settled
        self._sleep = sleep
        self._clock = clock
        self._urls = {
            "storefront": config.storefront_url,
            "orders": config.orders_url,
            "inventory": config.inventory_url,
        }
        self._http = httpx.Client(
            transport=transport, headers={"X-Admin-Token": config.admin_token}
        )

    # ------------------------------------------------------------ HealthProbe

    def recovered(self, run_id: int) -> bool:
        return self._until(self._recovered_now)

    def quiescent(self, run_id: int) -> bool:
        return self._until(lambda _deadline: self._writes_settled())

    def close(self) -> None:
        self._http.close()

    def baseline(self, run_id: int | None) -> HealthReport:
        """Check every service until all pass or the window ends; return the last check."""
        reports: list[HealthReport] = []

        def passed(deadline: float) -> bool:
            reports.append(self.check(deadline))
            return reports[-1]["healthy"]

        self._until(passed)
        return reports[-1]

    # ---------------------------------------------------------------- checks

    def check(self, deadline: float | None = None) -> HealthReport:
        services = {name: _health(self._read(name, deadline)) for name in self._urls}
        return {
            "checked_at": datetime.now(UTC).isoformat(),
            "healthy": all(s["status"] == "ok" and s["at_baseline"] for s in services.values()),
            "services": services,
        }

    def _recovered_now(self, deadline: float) -> bool:
        readings = {name: self._read(name, deadline) for name in self._urls}
        states: dict[str, dict[str, Any]] = {}
        for name, reading in readings.items():
            if reading is None or reading[0].get("status") != "ok":
                return False
            states[name] = reading[1]
        return not any(fault.in_effect(states) for fault in FAULT_INJECTORS.values())

    def _until(self, passed: Callable[[float], bool]) -> bool:
        """Run ``passed(deadline)`` until it returns True or the window ends."""
        deadline = self._clock() + self.window_s
        while True:
            if passed(deadline):
                return True
            if self._clock() + RETRY_S >= deadline:
                return False
            self._sleep(RETRY_S)

    def _read(self, name: str, deadline: float | None) -> Reading:
        timeout = REQUEST_TIMEOUT_S
        if deadline is not None:
            timeout = max(0.1, min(timeout, deadline - self._clock()))
        url = self._urls[name]
        try:
            return self._get(f"{url}/health", timeout), self._get(f"{url}/admin/state", timeout)
        except (httpx.HTTPError, ValueError):  # unreachable, non-2xx, or not JSON
            return None

    def _get(self, url: str, timeout: float) -> dict[str, Any]:
        response = self._http.get(url, timeout=timeout)
        response.raise_for_status()
        data: dict[str, Any] = response.json()
        return data


def _health(reading: Reading) -> ServiceHealth:
    if reading is None:
        return {"status": "unreachable", "dependencies": {}, "at_baseline": False}
    health, state = reading
    return {
        "status": str(health.get("status", "unknown")),
        "dependencies": {str(k): bool(v) for k, v in health.get("dependencies", {}).items()},
        "at_baseline": not state.get("injections")
        and not state.get("fixes")
        and state.get("config_version") == BASELINE_VERSION,
    }
