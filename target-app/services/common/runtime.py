"""Wiring shared by every service: logging, telemetry middleware, admin API."""

from __future__ import annotations

from dataclasses import dataclass, field

from fastapi import FastAPI

from services.common.admin_api import create_admin_router
from services.common.config import env_optional
from services.common.logs import configure_logging
from services.common.state_file import JsonStateFile
from services.common.telemetry import RunContext, Telemetry, TelemetryConfig, TelemetryMiddleware


@dataclass(frozen=True)
class CommonConfig:
    admin_token: str | None = None
    run_context_path: str | None = None
    telemetry: TelemetryConfig = field(default_factory=TelemetryConfig)

    @classmethod
    def from_env(cls) -> CommonConfig:
        return cls(
            admin_token=env_optional("ADMIN_TOKEN"),
            run_context_path=env_optional("RUN_CONTEXT_PATH"),
            telemetry=TelemetryConfig.from_env(),
        )


class ServiceRuntime:
    def __init__(self, service: str, config: CommonConfig) -> None:
        configure_logging(service)
        self.service = service
        self.config = config
        self.run_context = RunContext(JsonStateFile(config.run_context_path))
        self.telemetry = Telemetry(service, config.telemetry, self.run_context)

    def install(self, app: FastAPI) -> None:
        app.add_middleware(TelemetryMiddleware, telemetry=self.telemetry)
        app.include_router(
            create_admin_router(
                self.service,
                self.config.admin_token,
                self.run_context,
                flush=self.telemetry.send_once,
            )
        )
