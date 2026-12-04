"""Telemetry sender (T-2).

Every second each service sends events in the control plane's ``/ingest`` format, one event
per POST, so the Live Console updates steadily rather than in bursts:

    {"run_id": 42, "service": "orders",
     "data": {"kind": "metric", "name": "request_count", "value": 12}}
    {"run_id": 42, "service": "orders",
     "data": {"kind": "log", "level": "error", "message": "..."}}

Metrics first, computed over the last 5 s of the current run's requests (a rolling window, so
values stay steady at a few checkouts a second): ``checkout_error_rate`` and
``checkout_p95_latency_ms`` over the service's own checkout step (storefront ``POST /checkout``,
orders ``POST /orders``, inventory ``POST /reserve``), when it had any; ``request_count``,
``error_count`` and ``memory_mb`` every time during a run (counts of 0 when no requests came in,
so a service whose traffic stops still reports), and outside a run only when the window had any
requests. Then up to 20 log lines logged since the last send.
Events are POSTed to ``TELEMETRY_URL`` with ``Authorization: Bearer <SERVICE_TOKEN>``, and
only while a run is set. With ``TELEMETRY_URL`` unset they go to stdout, one JSON line each.
A failed send (2 s timeout) logs a warning and drops the rest of the window; it never
affects requests. A metric that ``/ingest`` rejects (422) is skipped silently.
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
from typing import Any

import httpx

from services.common.config import env_optional, env_str
from services.common.state_file import JsonStateFile

logger = logging.getLogger(__name__)

SEND_TIMEOUT_S = 2.0
SLOW_RESPONSE_MS = 1000.0
LOG_BUFFER_MAX = 500
SAMPLE_BUFFER_MAX = 10_000  # far more than 5 s of requests at the load generator's rate
MAX_LOGS_PER_WINDOW = 20
MAX_LOG_CHARS = 1000
MAX_RUN_ID = 2_147_483_647  # /ingest takes a positive 32-bit run id
UNTRACKED_PREFIXES = ("/health", "/admin")  # not shopper traffic
INGEST_LEVELS = {"INFO": "info", "WARNING": "warning", "ERROR": "error", "CRITICAL": "error"}


def valid_run_id(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and 0 < value <= MAX_RUN_ID:
        return value
    return None


@dataclass(frozen=True)
class TelemetryConfig:
    url: str | None = None
    service_token: str = ""
    interval_s: float = 1.0  # how often events are sent
    window_s: float = 5.0  # how far back the metrics look

    @classmethod
    def from_env(cls) -> TelemetryConfig:
        return cls(url=env_optional("TELEMETRY_URL"), service_token=env_str("SERVICE_TOKEN", ""))


class RunContext:
    """The current run id, persisted so it survives a crash/restart."""

    def __init__(self, store: JsonStateFile) -> None:
        self._store = store
        # An unusable saved value (e.g. a string id from before /ingest took integers) means no run.
        self.run_id: int | None = valid_run_id(store.load().get("run_id"))

    def set(self, run_id: int | None) -> None:
        self.run_id = run_id
        self._store.save({"run_id": run_id})


# The fault knobs and admin API log what the control plane did ("admin: injected f1_db_failure
# ..."). Those lines stay in the container's own logs but are never sent: agents and the Live
# Console must see only symptoms, and decoys must stay unlabeled (FR-13).
PRIVATE_LOGGERS = frozenset({"services.common.knobs", "services.common.admin_api"})


@dataclass(frozen=True)
class _Sample:
    at: float  # time.monotonic()
    run_id: int | None
    latency_ms: float
    error: bool
    checkout: bool


class _LogBuffer(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.records: deque[tuple[int, str, str]] = deque(maxlen=LOG_BUFFER_MAX)

    def emit(self, record: logging.LogRecord) -> None:
        if record.name == __name__:
            return  # the sender's own failure warnings must not feed back into telemetry
        if record.name in PRIVATE_LOGGERS:
            return  # admin activity would name the injected fault and label the decoys
        self.records.append((record.levelno, record.levelname, record.getMessage()))


def pick_logs(records: list[tuple[int, str, str]]) -> list[tuple[int, str, str]]:
    """At most MAX_LOGS_PER_WINDOW lines: when over the cap, WARNING and above go first."""
    if len(records) <= MAX_LOGS_PER_WINDOW:
        return records
    important = [r for r in records if r[0] >= logging.WARNING]
    rest = [r for r in records if r[0] < logging.WARNING]
    return (important + rest)[:MAX_LOGS_PER_WINDOW]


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
    def __init__(
        self,
        service: str,
        config: TelemetryConfig,
        run_context: RunContext,
        checkout_route: tuple[str, str] | None = None,
    ) -> None:
        self.service = service
        self.config = config
        self.run_context = run_context
        # The service's step in a checkout, e.g. ("POST", "/reserve"); only it feeds checkout_*.
        self.checkout_route = checkout_route
        self.samples: deque[_Sample] = deque(maxlen=SAMPLE_BUFFER_MAX)
        # Simulated memory on top of the process's own (Inventory's F3 leak).
        self.extra_memory_mb: Callable[[], float] = lambda: 0.0
        self.logs = _LogBuffer()
        self._client = httpx.AsyncClient(timeout=SEND_TIMEOUT_S)
        self._task: asyncio.Task[None] | None = None

    def record(self, latency_ms: float, error: bool, checkout: bool = False) -> None:
        self.samples.append(
            _Sample(time.monotonic(), self.run_context.run_id, latency_ms, error, checkout)
        )

    def build_events(self) -> list[dict[str, Any]]:
        """The current window as /ingest events: metrics first, then the logs since last time."""
        cutoff = time.monotonic() - self.config.window_s
        while self.samples and self.samples[0].at < cutoff:
            self.samples.popleft()
        # Requests from before the current run (or between runs) never count toward it.
        window = [s for s in self.samples if s.run_id == self.run_context.run_id]
        count, errors = len(window), sum(s.error for s in window)
        checkout = [s for s in window if s.checkout]
        checkout_errors = sum(s.error for s in checkout)
        latencies = sorted(s.latency_ms for s in checkout)
        records = list(self.logs.records)
        self.logs.records.clear()

        metrics: dict[str, float] = {}
        if latencies:  # checkout_* cover only this service's checkout step
            p95 = latencies[max(1, math.ceil(0.95 * len(latencies))) - 1]
            metrics["checkout_error_rate"] = round(checkout_errors / len(latencies), 4)
            metrics["checkout_p95_latency_ms"] = round(p95, 2)
        # During a run these go out every second even when the window had no requests (a count
        # of 0), so a service that stops getting traffic shows that instead of going silent.
        if count or self.run_context.run_id is not None:
            memory = round(memory_mb() + self.extra_memory_mb(), 2)
            metrics.update(request_count=count, error_count=errors, memory_mb=memory)
        data: list[dict[str, Any]] = [
            {"kind": "metric", "name": n, "value": v} for n, v in metrics.items()
        ]
        for _, levelname, message in pick_logs(records):
            message = message.replace("\x00", "")[:MAX_LOG_CHARS]
            if message:
                level = INGEST_LEVELS.get(levelname, "info")
                data.append({"kind": "log", "level": level, "message": message})
        return [
            {"run_id": self.run_context.run_id, "service": self.service, "data": d} for d in data
        ]

    async def send_once(self) -> None:
        """Build and deliver one window. Never raises."""
        events = self.build_events()
        if self.config.url is None:
            for event in events:
                sys.stdout.write(json.dumps(event) + "\n")
            sys.stdout.flush()
            return
        if self.run_context.run_id is None:
            return  # outside a run there is nothing for the control plane to attach events to
        headers = {"Authorization": f"Bearer {self.config.service_token}"}
        for event in events:
            try:
                response = await self._client.post(self.config.url, json=event, headers=headers)
                if response.status_code == 422 and event["data"]["kind"] == "metric":
                    continue  # /ingest doesn't accept this metric name (yet)
                response.raise_for_status()
            except Exception as exc:
                logger.warning(
                    f"telemetry send to {self.config.url} failed: "
                    f"{type(exc).__name__}: {exc}; rest of window dropped"
                )
                return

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

    A 5xx response or an unhandled exception is an error; a 4xx is not. A request slower
    than ``SLOW_RESPONSE_MS`` logs a WARNING (helps diagnose F4, and makes D3 visible).
    """

    def __init__(
        self, app: Callable[[Scope, Receive, Send], Awaitable[None]], telemetry: Telemetry
    ) -> None:
        self.app = app
        self.telemetry = telemetry
        # The service's own logger: this module's logger is kept out of telemetry.
        self.log = logging.getLogger(telemetry.service)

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

        method, path = scope["method"], scope["path"]
        try:
            await self.app(scope, receive, send_wrapper)
        except Exception:
            status = 500
            self.log.exception(f"unhandled error on {method} {path}")
            raise
        finally:
            latency_ms = (time.perf_counter() - started) * 1000
            checkout = (method, path) == self.telemetry.checkout_route
            self.telemetry.record(latency_ms, error=status >= 500, checkout=checkout)
            if latency_ms > SLOW_RESPONSE_MS:
                self.log.warning(f"slow response on {method} {path}: {latency_ms:.0f} ms")
