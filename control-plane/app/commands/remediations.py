"""Fixed-scope remediation commands matching the existing scenario catalog."""

from dataclasses import dataclass

from app.bus.events import Service
from app.commands.base import Command
from app.db.models import ActionRisk


class RevertOrdersDBConfig(Command):
    name = "revert_orders_db_config"
    risk = ActionRisk.high


class RollbackDeployment(Command):
    name = "rollback_deployment"
    risk = ActionRisk.high


class DisableLeakAndRestart(Command):
    name = "disable_leak_and_restart"
    risk = ActionRisk.high


class EnableOrdersTimeoutFallback(Command):
    name = "enable_orders_timeout_fallback"
    risk = ActionRisk.high


class RestartRedis(Command):
    name = "restart_redis"
    risk = ActionRisk.high


@dataclass(frozen=True)
class Remedy:
    command: type[Command]
    services: tuple[Service, ...]
    indication: str


REMEDIES = (
    Remedy(RevertOrdersDBConfig, ("orders",), "Orders database pool/configuration failure"),
    Remedy(RollbackDeployment, ("orders",), "Faulty Orders deployment causing checkout errors"),
    Remedy(DisableLeakAndRestart, ("inventory",), "Inventory memory leak and crash loop"),
    Remedy(
        EnableOrdersTimeoutFallback,
        ("orders", "inventory"),
        "Slow Inventory dependency affecting Orders checkout; enable Orders fallback",
    ),
    Remedy(RestartRedis, ("storefront", "orders"), "Redis cache outage"),
)
