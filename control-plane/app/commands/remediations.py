"""One Command per fix (T-6). ``execute`` is the base class's: it sends the fix name with
its settings and the Gate's idempotency key. A reversible fix's ``undo`` sends ``<name>/undo``.
"""

from dataclasses import dataclass

from app.bus.events import Service
from app.commands.base import Command
from app.db.models import ActionRisk
from app.target.client import TargetClient


def _undo(self: Command, target: TargetClient) -> None:
    target.send(f"{self.name}/undo", self.settings)


class RevertOrdersDbConfig(Command):
    """F1's fix: rebuild orders' database engine with the default config."""

    name = "revert_orders_db_config"
    risk = ActionRisk.high
    reversible = True
    undo = _undo


class EnableOrdersTimeoutFallback(Command):
    """F4's fix: orders gives up on inventory after 1 s and accepts the order as pending."""

    name = "enable_orders_timeout_fallback"
    risk = ActionRisk.low
    reversible = True
    undo = _undo


class RollbackDeployment(Command):
    """F2's fix: roll ``service`` (default storefront) back to its previous version."""

    name = "rollback_deployment"
    risk = ActionRisk.high
    reversible = True
    undo = _undo


class DisableLeakAndRestart(Command):
    """F3's fix: turn off inventory's leaking path, then restart it."""

    name = "disable_leak_and_restart"
    risk = ActionRisk.high


class RestartRedis(Command):
    """F5's fix: reconnect storefront to the real Redis."""

    name = "restart_redis"
    risk = ActionRisk.high


# Concrete class identity prevents an unrelated command from spoofing a remedy name.
REMEDIATION_COMMANDS = (
    RevertOrdersDbConfig,
    EnableOrdersTimeoutFallback,
    RollbackDeployment,
    DisableLeakAndRestart,
    RestartRedis,
)


@dataclass(frozen=True)
class Remedy:
    """What a fix is for, shown to the Remediator; ``services`` is where the problem shows up."""

    command: type[Command]
    services: tuple[Service, ...]
    indication: str


REMEDIES = (
    Remedy(RevertOrdersDbConfig, ("orders",), "Orders database pool/configuration failure"),
    Remedy(
        RollbackDeployment,
        ("storefront",),
        "A bad storefront deployment breaking its calls to orders (checkout errors)",
    ),
    Remedy(DisableLeakAndRestart, ("inventory",), "Inventory memory leak and crash loop"),
    Remedy(
        EnableOrdersTimeoutFallback,
        ("orders", "inventory"),
        "Slow Inventory dependency affecting Orders checkout; enable Orders fallback",
    ),
    Remedy(RestartRedis, ("storefront",), "Storefront's Redis cache outage"),
)
