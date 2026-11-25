"""Telemetry sender (T-2).

Every 5 s each service sends one batch covering the window since the last one:

    {"run_id": "uuid-or-null", "service": "orders", "sent_at": "ISO-8601",
     "metrics": {"request_count": 0, "error_count": 0, "error_rate": 0.0,
                 "p95_latency_ms": 0.0, "memory_mb": 0.0},
     "logs": [{"recorded_at": "ISO-8601", "level": "ERROR", "message": "..."}]}

It is POSTed to ``TELEMETRY_URL`` with ``X-Service-Token: <SERVICE_TOKEN>``, or
written to stdout as one JSON line when ``TELEMETRY_URL`` is unset. A failed send
(2 s timeout) logs a warning and drops the batch; it never affects requests.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import sys
import time
from collections import deque
from collections.abc import Awaitable, Callable, MutableMapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx

from services.common.config import env_optional, env_str
from services.common.state_file import JsonStateFile

logger = logging.getLogger(__name__)

SEND_TIMEOUT_S = 2.0
LOG_BUFFER_MAX = 500
UNTRACKED_PREFIXES = ("/health", "/admin")  # not shopper traffic


@dataclass(frozen=True)
class TelemetryConfig:
    url: str | None = None
    service_token: str = ""
    interval_s: float = 5.0

    @classmethod
    def from_env(cls) -> TelemetryConfig:
        return cls(url=env_optional("TELEMETRY_URL"), service_token=env_str("SERVICE_TOKEN", ""))


class RunContext:
    """The current run id, persisted so it survives a crash/restart."""

    def __init__(self, store: JsonStateFile) -> None:
        self._store = store
        value = store.load().get("run_id")
        self.run_id: str | None = value if isinstance(value, str) else None

    def set(self, run_id: str | None) -> None:
        self.run_id = run_id
        self._store.save({"run_id": run_id})


class _LogBuffer(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.records: deque[dict[str, str]] = deque(maxlen=LOG_BUFFER_MAX)

    def emit(self, record: logging.LogRecord) -> None:
        recorded_at = datetime.fromtimestamp(record.created, UTC).isoformat()
        self.records.append(
            {"recorded_at": recorded_at, "level": record.levelname, "message": record.getMessage()}
        )


def memory_mb() -> float:
    """Resident memory (VmRSS) in MB; Linux only, 0.0 elsewhere."""
    try:
        with open("/proc/self/status", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return round(int(line.split()[1]) / 1024, 2)
    except OSError:
        pass
    return 0.0


class Telemetry:
    def __init__(self, service: str, config: TelemetryConfig, run_context: RunContext) -> None:
        self.service = service
        self.config = config
        self.run_context = run_context
        self.request_count = 0
        self.error_count = 0
        self.latencies_ms: list[float] = []
        self.logs = _LogBuffer()
        self._client = httpx.AsyncClient(timeout=SEND_TIMEOUT_S)
        self._task: asyncio.Task[None] | None = None

    def record(self, latency_ms: float, error: bool) -> None:
        self.request_count += 1
        self.error_count += int(error)
        self.latencies_ms.append(latency_ms)

    def build_batch(self) -> dict[str, Any]:
        count, errors, latencies = self.request_count, self.error_count, sorted(self.latencies_ms)
        self.request_count, self.error_count, self.latencies_ms = 0, 0, []
        p95 = latencies[max(1, math.ceil(0.95 * len(latencies))) - 1] if latencies else 0.0
        logs = list(self.logs.records)
        self.logs.records.clear()
        return {
            "run_id": self.run_context.run_id,
            "service": self.service,
            "sent_at": datetime.now(UTC).isoformat(),
            "metrics": {
                "request_count": count,
                "error_count": errors,
                "error_rate": round(errors / count, 4) if count else 0.0,
                "p95_latency_ms": round(p95, 2),
                "memory_mb": memory_mb(),
            },
            "logs": logs,
        }

    async def send_once(self) -> None:
        """Build and deliver one batch. Never raises."""
        batch = self.build_batch()
        if self.config.url is None:
            sys.stdout.write(json.dumps(batch) + "\n")
            sys.stdout.flush()
            return
        try:
            response = await self._client.post(
                self.config.url, json=batch, headers={"X-Service-Token": self.config.service_token}
            )
            response.raise_for_status()
        except Exception as exc:
            logger.warning(
                f"telemetry send to {self.config.url} failed: "
                f"{type(exc).__name__}: {exc}; batch dropped"
            )

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self.config.interval_s)
            await self.send_once()

    async def start(self) -> None:
        logging.getLogger().addHandler(self.logs)
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        logging.getLogger().removeHandler(self.logs)
        await self._client.aclose()


Scope = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[MutableMapping[str, Any]]]
Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]


class TelemetryMiddleware:
    """Pure ASGI middleware that records request latency and errors.

    A 5xx response or an unhandled exception is an error; a 4xx is not.
    """

    def __init__(
        self, app: Callable[[Scope, Receive, Send], Awaitable[None]], telemetry: Telemetry
    ) -> None:
        self.app = app
        self.telemetry = telemetry

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"].startswith(UNTRACKED_PREFIXES):
            await self.app(scope, receive, send)
            return
        status = 500
        started = time.perf_counter()

        async def send_wrapper(message: MutableMapping[str, Any]) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception:
            status = 500
            logger.exception(f"unhandled error on {scope['method']} {scope['path']}")
            raise
        finally:
            self.telemetry.record((time.perf_counter() - started) * 1000, error=status >= 500)
