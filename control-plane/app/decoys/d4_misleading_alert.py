"""D4: the run's real alerts get a plausible but wrong title. Control plane only."""

from typing import Any

from app.decoys.registry import DecoyRegistry
from app.faults.base import AdminApi, Injector
from app.scenarios.spec import MisleadingAlert


class MisleadingAlertInjector(Injector):
    kind = "d4_misleading_alert"
    settings_model = MisleadingAlert

    def __init__(self, registry: DecoyRegistry) -> None:
        self.registry = registry

    def inject(self, admin: AdminApi, operation_id: str, settings: dict[str, Any]) -> None:
        self.registry.apply(operation_id, settings["message"])  # never reaches the target

    def revert(self, admin: AdminApi, injection_id: str) -> None:
        self.registry.revert(injection_id)
