"""Deterministic rules that match exact error logs from simulated services."""

from typing import Any

from app.bus.events import Event, Log, TelemetryEvent
from app.commands.base import Command
from app.commands.remediations import (
    DisableLeakAndRestart,
    EnableOrdersTimeoutFallback,
    RestartRedis,
    RevertOrdersDbConfig,
    RollbackDeployment,
)
from app.responders.tools import ResponderTools


class RunbookResponder:
    def respond(self, event: Event, tools: ResponderTools) -> dict[str, Any] | None:
        if not isinstance(event, TelemetryEvent) or event.run_id != tools.run_id:
            return None
        if not isinstance(event.data, Log) or event.data.level != "error":
            return None

        message = event.data.message
        command: Command
        if event.service == "orders" and message == "DB_POOL_EXHAUSTED":
            command = RevertOrdersDbConfig()
            reasoning = "Orders reports database connection pool exhaustion."
        elif message == "DEPLOY_CONFIG_INVALID":
            command = RollbackDeployment(service=event.service)
            reasoning = f"{event.service} reports an invalid deployment configuration."
        elif event.service == "inventory" and message == "MEMORY_LEAK_RESTART":
            command = DisableLeakAndRestart()
            reasoning = "Inventory reports a restart caused by its memory leak."
        elif event.service == "orders" and message == "CHECKOUT_INVENTORY_TIMEOUT":
            command = EnableOrdersTimeoutFallback()
            reasoning = "Orders reports an Inventory timeout on the checkout path."
        elif message == "REDIS_UNAVAILABLE":
            command = RestartRedis()
            reasoning = f"{event.service} reports that Redis is unavailable."
        else:
            return None

        return tools.propose_action(
            command,
            reasoning=reasoning,
            cited_event_ids=[event.id],
            deduplicate=True,
        )
