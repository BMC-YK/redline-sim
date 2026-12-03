"""Wiring shared by every service: logging, telemetry middleware, admin API, knobs."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from fastapi import FastAPI

from services.common.admin_api import create_admin_router
from services.common.config import env_optional
from services.common.knobs import FixSpec, Knobs
from services.common.logs import configure_logging
from services.common.state_file import JsonStateFile
from services.common.telemetry import RunContext, Telemetry, TelemetryConfig, TelemetryMiddleware

NOISE_INTERVAL_S = 5.0  # D1: one warning per interval


def exit_process() -> None:
    os._exit(0)  # Docker's restart policy brings the service back


@dataclass(frozen=True)
class CommonConfig:
    admin_token: str | None = None
    run_context_path: str | None = None
    knob_state_path: str | None = None
    telemetry: TelemetryConfig = field(default_factory=TelemetryConfig)

    @classmethod
    def from_env(cls) -> CommonConfig:
        return cls(
            admin_token=env_optional("ADMIN_TOKEN"),
            run_context_path=env_optional("RUN_CONTEXT_PATH"),
            knob_state_path=env_optional("KNOB_STATE_PATH"),
            telemetry=TelemetryConfig.from_env(),
        )


class ServiceRuntime:
    def __init__(
        self,
        service: str,
        config: CommonConfig,
        *,
        checkout_route: tuple[str, str],
        kinds: tuple[str, ...] = (),
        fixes: Mapping[str, FixSpec] | None = None,
        restart: Callable[[], None] = exit_process,
    ) -> None:
        configure_logging(service)
        self.service = service
        self.config = config
        self.restart = restart
        self.run_context = RunContext(JsonStateFile(config.run_context_path))
        self.telemetry = Telemetry(
            service, config.telemetry, self.run_context, checkout_route=checkout_route
        )
        self.knobs = Knobs(service, JsonStateFile(config.knob_state_path), kinds, fixes or {})
        self.noise_interval_s = NOISE_INTERVAL_S
        self._noise: asyncio.Task[None] | None = None

    def install(self, app: FastAPI) -> None:
        app.add_middleware(TelemetryMiddleware, telemetry=self.telemetry)
        app.include_router(
            create_admin_router(
                self.service,
                self.config.admin_token,
                self.run_context,
                flush=self.telemetry.send_once,
                knobs=self.knobs,
                restart=self.restart,
            )
        )

    async def start(self) -> None:
        await self.telemetry.start()
        self._noise = asyncio.create_task(self._noisy_warnings())

    async def stop(self) -> None:
        if self._noise is not None:
            self._noise.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._noise
        await self.telemetry.stop()

    async def _noisy_warnings(self) -> None:
        """D1: a harmless warning line while the decoy is on for this service."""
        log = logging.getLogger(self.service)
        while True:
            await asyncio.sleep(self.noise_interval_s)
            settings = self.knobs.active("d1_noisy_warnings")
            if settings is not None and settings["service"] == self.service:
                log.warning(settings["message"])
