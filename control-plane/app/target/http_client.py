"""TargetClient over HTTP: maps the control plane's commands to the target's admin API.

    inject_fault / inject_decoy  -> POST /admin/injections on the kind's service
                                    (d4_misleading_alert -> the in-process DecoyRegistry)
    revert_injection             -> DELETE /admin/injections/{id} on all three services,
                                    retrying connection errors within one shared 10 s deadline
    reset_environment            -> POST /admin/reset on all three services
    <fix name>                   -> POST /admin/actions/{name}  (Idempotency-Key header),
                                    retrying no-answer errors for FIX_RETRY_WINDOW_S
    <fix name>/undo              -> POST /admin/actions/{name}/undo

Every failure raises TargetError. The contract is in target-app/README.md.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

import httpx2 as httpx

from app.decoys import decoy_injectors
from app.decoys.registry import DECOY_REGISTRY, DecoyRegistry
from app.faults import FAULT_INJECTORS
from app.faults.base import Injector
from app.target.client import TargetConfig, TargetError

SERVICES = ("storefront", "orders", "inventory")
FIX_SERVICES = {
    "revert_orders_db_config": "orders",
    "enable_orders_timeout_fallback": "orders",
    "disable_leak_and_restart": "inventory",
    "restart_redis": "storefront",
}
ROLLBACK = "rollback_deployment"  # routed by its `service` setting, default storefront
# One deadline for a whole revert. With Traffic.stop's 15 s drain, this keeps the Runner's
# cleanup inside its 30 s budget, and it still covers one inventory restart (F3).
REVERT_WINDOW_S = 10.0
RETRY_BACKOFF_S = 1.0
# A fix that gets no answer is retried for this long: longer than Inventory's 5 s simulated
# restart, so a fix sent mid-restart still lands. The Idempotency-Key makes a resend safe even
# if the first one did arrive; a fix without a key is never resent.
FIX_RETRY_WINDOW_S = 8.0
# A write whose answer never came may still be applied a moment later. The target's handlers
# are quick, so once the client has given up, a late apply lands within this long.
LATE_WRITE_GRACE_S = 3.0


class HttpTargetClient:
    def __init__(
        self,
        config: TargetConfig,
        *,
        registry: DecoyRegistry = DECOY_REGISTRY,
        transport: httpx.BaseTransport | None = None,
        timeout_s: float = 10.0,
        revert_window_s: float = REVERT_WINDOW_S,
        fix_retry_window_s: float = FIX_RETRY_WINDOW_S,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.registry = registry
        self.revert_window_s = revert_window_s
        self.fix_retry_window_s = fix_retry_window_s
        self._sleep = sleep
        self._clock = clock
        self._timeout_s = timeout_s
        self._writes = threading.Lock()  # the Gate calls in from a thread pool
        self._writes_in_flight = 0
        self._settles_at = float("-inf")
        self._urls = {
            "storefront": config.storefront_url,
            "orders": config.orders_url,
            "inventory": config.inventory_url,
        }
        self._http = httpx.Client(
            timeout=timeout_s, transport=transport, headers={"X-Admin-Token": config.admin_token}
        )
        self._injectors: dict[str, Injector] = {**FAULT_INJECTORS, **decoy_injectors(registry)}

    # ---------------------------------------------------------- TargetClient

    def send(
        self, command: str, settings: dict[str, Any], idempotency_key: str | None = None
    ) -> None:
        if command in ("inject_fault", "inject_decoy"):
            self._inject(settings)
        elif command == "revert_injection":
            injection_id = str(settings["injection_id"])
            self.registry.revert(injection_id)
            self.revert_everywhere(injection_id)
        elif command == "reset_environment":
            for service in SERVICES:
                self.post(service, "/admin/reset", {})
            self.registry.clear()
        elif command.endswith("/undo"):
            name = command.removesuffix("/undo")
            self._request(
                self._fix_service(name, settings), "POST", f"/admin/actions/{name}/undo", {}
            )
        elif command in FIX_SERVICES or command == ROLLBACK:
            self._send_fix(self._fix_service(command, settings), command, idempotency_key)
        else:
            raise TargetError(f"unknown target command {command!r}")

    def _inject(self, settings: dict[str, Any]) -> None:
        rest = dict(settings)
        kind = str(rest.pop("kind", ""))
        operation_id = str(rest.pop("operation_id", ""))
        injector = self._injectors.get(kind)
        if injector is None or not operation_id:
            raise TargetError(f"cannot inject {kind!r} (operation id {operation_id!r})")
        try:
            clean = injector.validate(rest)
        except ValueError as exc:  # pydantic's ValidationError is a ValueError
            raise TargetError(f"invalid settings for {kind}: {exc}") from exc
        injector.inject(self, operation_id, clean)

    def _send_fix(self, service: str, name: str, idempotency_key: str | None) -> None:
        path = f"/admin/actions/{name}"
        if idempotency_key is None:
            self._request(service, "POST", path, {})
            return
        headers = {"Idempotency-Key": idempotency_key}
        deadline = self._clock() + self.fix_retry_window_s
        while True:
            remaining = deadline - self._clock()
            try:
                self._request(
                    service,
                    "POST",
                    path,
                    {},
                    headers=headers,
                    timeout_s=min(self._timeout_s, max(RETRY_BACKOFF_S, remaining)),
                )
                return
            except _Unreachable:
                if deadline - self._clock() <= RETRY_BACKOFF_S:
                    raise
                self._sleep(RETRY_BACKOFF_S)

    @staticmethod
    def _fix_service(name: str, settings: dict[str, Any]) -> str:
        if name == ROLLBACK:
            return str(settings.get("service", "storefront"))
        service = FIX_SERVICES.get(name)
        if service is None:
            raise TargetError(f"unknown fix {name!r}")
        return service

    # ------------------------------------------------------------- AdminApi

    def post(self, service: str, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return self._request(service, "POST", path, body)

    def revert_everywhere(self, injection_id: str) -> None:
        """DELETE on every service; each treats an unknown id as success (and tombstones it).

        Connection errors are retried, so a service that is restarting (F3) still gets the
        revert. All three services share one deadline, ``revert_window_s`` from the start of
        the call, and no request may run past it: the Runner budgets 30 s for its whole
        cleanup, which also includes stopping traffic.
        """
        deadline = self._clock() + self.revert_window_s
        for service in SERVICES:
            while True:
                remaining = deadline - self._clock()
                if remaining <= 0:
                    raise TargetError(
                        f"could not revert {injection_id} on {service} within "
                        f"{self.revert_window_s:.0f}s"
                    )
                try:
                    self._request(
                        service,
                        "DELETE",
                        f"/admin/injections/{injection_id}",
                        None,
                        timeout_s=min(self._timeout_s, remaining),
                    )
                    break
                except _Unreachable:
                    self._sleep(min(RETRY_BACKOFF_S, max(0.0, deadline - self._clock())))

    def writes_settled(self) -> bool:
        """True when no write is in flight and none whose outcome is unknown can still land
        (the Referee's quiesce, through TargetHealthProbe.quiescent)."""
        with self._writes:
            return self._writes_in_flight == 0 and self._clock() >= self._settles_at

    # ---------------------------------------------------------------- HTTP

    def _request(
        self,
        service: str,
        method: str,
        path: str,
        body: dict[str, Any] | None,
        headers: dict[str, str] | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        url = self._urls.get(service)
        if url is None:
            raise TargetError(f"unknown target service {service!r}")
        with self._writes:
            self._writes_in_flight += 1
        try:
            response = self._http.request(
                method, url + path, json=body, headers=headers, timeout=timeout_s or self._timeout_s
            )
        except httpx.TransportError as exc:
            if not isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout):
                # Sent, but no answer: the target may still apply it.
                with self._writes:
                    self._settles_at = max(self._settles_at, self._clock() + LATE_WRITE_GRACE_S)
            raise _Unreachable(f"{service} {method} {path}: {type(exc).__name__}: {exc}") from exc
        finally:
            with self._writes:
                self._writes_in_flight -= 1
        if not response.is_success:
            raise TargetError(
                f"{service} {method} {path} returned HTTP {response.status_code}: "
                f"{response.text[:200]}"
            )
        data: dict[str, Any] = response.json()
        return data

    def close(self) -> None:
        self._http.close()


class _Unreachable(TargetError):
    """The service didn't answer at all (as opposed to answering with an error)."""
