"""Remediation commands supported by the simulator runbook."""

from app.commands.base import Command
from app.db.models import ActionRisk


class RevertOrdersDbConfig(Command):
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
