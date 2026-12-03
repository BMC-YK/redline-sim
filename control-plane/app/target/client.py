"""How the control plane talks to the target app's admin API.

Only the Approval Gate holds a TargetClient. Commands receive it as an
argument to execute(), so nothing else can reach the target directly.
"""

import os
from dataclasses import dataclass
from typing import Any, Protocol, Self


@dataclass(frozen=True)
class TargetConfig:
    """Where the target app's admin APIs live. deploy.yml sets these on Cloud Run.

    The defaults match target-app/docker-compose.vm.yml on localhost. With no
    TARGET_ADMIN_TOKEN the target rejects every admin call.
    """

    storefront_url: str
    orders_url: str
    inventory_url: str
    loadgen_url: str
    admin_token: str

    @classmethod
    def from_env(cls) -> Self:
        def url(name: str, default: str) -> str:
            return os.environ.get(name, default).strip().rstrip("/")

        return cls(
            storefront_url=url("TARGET_STOREFRONT_URL", "http://localhost:8001"),
            orders_url=url("TARGET_ORDERS_URL", "http://localhost:8002"),
            inventory_url=url("TARGET_INVENTORY_URL", "http://localhost:8003"),
            loadgen_url=url("TARGET_LOADGEN_URL", "http://localhost:8090"),
            admin_token=os.environ.get("TARGET_ADMIN_TOKEN", ""),
        )


class TargetError(Exception):
    """The target app rejected a command or could not be reached."""


class TargetClient(Protocol):
    def send(
        self, command: str, settings: dict[str, Any], idempotency_key: str | None = None
    ) -> None:
        """Run one command on the target. Raises TargetError on failure.

        idempotency_key: the target must apply a command at most once per key.
        A repeat send with a key it has already applied succeeds without
        applying the command again. The gate passes "action-<action id>", so a
        retried approval (e.g. after the database commit failed) is safe.
        """
        ...
