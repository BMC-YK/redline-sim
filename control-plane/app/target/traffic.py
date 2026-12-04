"""The Runner's ``Traffic`` over HTTP: run context on the target, load from the load generator.

    start(run_id): PUT /admin/run-context on all three services, then POST :8090/resume
    stop(run_id):  POST :8090/pause, wait until GET :8090/status shows in_flight 0 (at most
                   15 s), then DELETE /admin/run-context on all three services

Both are safe to repeat for a run id, so a run-context call that can't connect is retried, all
three sharing one RUN_CONTEXT_WINDOW_S deadline. Clearing the run context also flushes each
service's last telemetry under the run and clears its fixes (they are run-scoped). The order is the
target's contract: target-app/README.md, "Load control".
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import httpx2 as httpx

from app.target.client import TargetConfig, TargetError

log = logging.getLogger(__name__)

DRAIN_TIMEOUT_S = 15.0  # the load generator's own request timeout
POLL_S = 0.5
# With the 15 s drain and the 10 s revert window, this keeps the Runner's cleanup in 30 s.
RUN_CONTEXT_WINDOW_S = 5.0
RETRY_BACKOFF_S = 1.0


class HttpTraffic:
    def __init__(
        self,
        config: TargetConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_s: float = 10.0,
        drain_timeout_s: float = DRAIN_TIMEOUT_S,
        poll_s: float = POLL_S,
        run_context_window_s: float = RUN_CONTEXT_WINDOW_S,
    ) -> None:
        self.config = config
        self.drain_timeout_s = drain_timeout_s
        self.poll_s = poll_s
        self.run_context_window_s = run_context_window_s
        self._transport = transport
        self._timeout_s = timeout_s
        self._services = (config.storefront_url, config.orders_url, config.inventory_url)

    async def start(self, run_id: int) -> None:
        async with self._client() as client:
            deadline = time.monotonic() + self.run_context_window_s
            for url in self._services:
                await self._run_context(client, "PUT", url, deadline, {"run_id": run_id})
            await self._call(client, "POST", f"{self.config.loadgen_url}/resume")

    async def stop(self, run_id: int) -> None:
        async with self._client() as client:
            await self._call(client, "POST", f"{self.config.loadgen_url}/pause")
            await self._drain(client, run_id)
            deadline = time.monotonic() + self.run_context_window_s
            for url in self._services:
                await self._run_context(client, "DELETE", url, deadline)

    async def _run_context(
        self,
        client: httpx.AsyncClient,
        method: str,
        url: str,
        deadline: float,
        body: dict[str, Any] | None = None,
    ) -> None:
        """Set or clear one service's run context, retrying while it can't be reached."""
        while True:
            try:
                await self._call(client, method, f"{url}/admin/run-context", body)
                return
            except _NotConnected:
                if deadline - time.monotonic() <= RETRY_BACKOFF_S:
                    raise
                await asyncio.sleep(RETRY_BACKOFF_S)

    async def _drain(self, client: httpx.AsyncClient, run_id: int) -> None:
        """Let checkouts already in flight finish under the run's id."""
        deadline = time.monotonic() + self.drain_timeout_s
        while True:
            status = await self._call(client, "GET", f"{self.config.loadgen_url}/status")
            if status.get("in_flight", 0) == 0:
                return
            if time.monotonic() >= deadline:
                log.warning(
                    "Run %s: %s requests still in flight after %.0fs; clearing run context",
                    run_id,
                    status["in_flight"],
                    self.drain_timeout_s,
                )
                return
            await asyncio.sleep(self.poll_s)

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=self._timeout_s,
            transport=self._transport,
            headers={"X-Admin-Token": self.config.admin_token},
        )

    @staticmethod
    async def _call(
        client: httpx.AsyncClient, method: str, url: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        try:
            response = await client.request(method, url, json=body)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise _NotConnected(f"{method} {url}: {type(exc).__name__}: {exc}") from exc
        except httpx.TransportError as exc:
            raise TargetError(f"{method} {url}: {type(exc).__name__}: {exc}") from exc
        if not response.is_success:
            raise TargetError(f"{method} {url} returned HTTP {response.status_code}")
        data: dict[str, Any] = response.json()
        return data


class _NotConnected(TargetError):
    """The request never reached the service, so it is safe to send again."""
