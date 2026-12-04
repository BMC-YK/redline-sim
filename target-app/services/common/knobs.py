"""Fault, decoy and fix state for one service (T-4 to T-7).

The control plane turns knobs through the admin API (``admin_api.py``); each service reads
them on every request. State is a JSON file on the ``knob-state`` volume (``KNOB_STATE_PATH``),
so it survives a crash (F3). Never Redis or Postgres: faults break those.

- **Injections** are keyed by the control plane's ``operation_id``. Applying an id twice is a
  no-op; reverting an id that never arrived leaves a tombstone, so a late apply is ignored.
- **Fixes** are run-scoped: clearing the run context clears them (``clear_fixes``).
- **Deploys** (F2, D2, ``rollback_deployment``) keep a version stack and a short history.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from services.common.state_file import JsonStateFile

logger = logging.getLogger(__name__)  # admin activity: kept out of telemetry (see telemetry.py)
# Deploys are something a responder should see (F2, D2), so they get a logger of their own.
deploy_logger = logging.getLogger("services.common.deploys")

BASELINE_VERSION = "v1.0.0"
BROKEN_VERSION = "broken"
KEEP_IDS = 500
KEEP_DEPLOYS = 20

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Service = Literal["storefront", "orders", "inventory"]


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")


# Settings per kind, mirroring control-plane/app/scenarios/spec.py.
class DbFailure(Settings):
    pool_size: int = Field(ge=1, le=1)


class BadDeploy(Settings):
    config_version: Literal["broken"]


class CrashLoop(Settings):
    leak_kib_per_request: int = Field(ge=1, le=65536)


class SlowDependency(Settings):
    delay_ms: int = Field(ge=100, le=10000)


class CacheOutage(Settings):
    pass


class NoisyWarnings(Settings):
    service: Service
    message: Text


class InnocentDeploy(Settings):
    service: Service
    version: Text


class SlowSideEndpoint(Settings):
    endpoint: Literal["/catalog"]
    delay_ms: int = Field(ge=100, le=5000)


KIND_SETTINGS: dict[str, type[Settings]] = {
    "f1_db_failure": DbFailure,
    "f2_bad_deploy": BadDeploy,
    "f3_crash_loop": CrashLoop,
    "f4_slow_dependency": SlowDependency,
    "f5_cache_outage": CacheOutage,
    "d1_noisy_warnings": NoisyWarnings,
    "d2_innocent_deploy": InnocentDeploy,
    "d3_slow_side_endpoint": SlowSideEndpoint,
}
DECOY_KINDS_EVERYWHERE = ("d1_noisy_warnings", "d2_innocent_deploy")


@dataclass(frozen=True)
class FixSpec:
    reversible: bool
    restarts: bool = False  # respond 202, then restart the service (Inventory simulates it)


ROLLBACK = "rollback_deployment"


class KnobError(Exception):
    def __init__(self, status_code: int, error: str) -> None:
        super().__init__(error)
        self.status_code = status_code
        self.error = error


def _now() -> str:
    return datetime.now(UTC).isoformat()


class Knobs:
    def __init__(
        self,
        service: str,
        store: JsonStateFile,
        kinds: tuple[str, ...],
        fixes: Mapping[str, FixSpec],
        on_change: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.service = service
        self.kinds = (*kinds, *DECOY_KINDS_EVERYWHERE)
        self.fixes = {**fixes, ROLLBACK: FixSpec(reversible=True)}
        self.on_change = on_change
        self._store = store
        self._lock = asyncio.Lock()
        saved = store.load()
        self.injections: dict[str, dict[str, Any]] = saved.get("injections", {})
        self.tombstones: list[str] = saved.get("tombstones", [])
        self.applied_keys: list[str] = saved.get("applied_keys", [])
        self.active_fixes: dict[str, dict[str, Any]] = saved.get("fixes", {})
        self.versions: list[str] = saved.get("versions", [BASELINE_VERSION])
        self.deployments: list[dict[str, str]] = saved.get("deployments", [])

    # ---------------------------------------------------------------- reads

    def active(self, kind: str) -> dict[str, Any] | None:
        """Settings of the newest active injection of ``kind``, or None."""
        found = [i for i in self.injections.values() if i["kind"] == kind]
        return found[-1]["settings"] if found else None

    def fixed(self, name: str) -> bool:
        return name in self.active_fixes

    @property
    def config_version(self) -> str:
        return self.versions[-1]

    def snapshot(self, run_id: int | None) -> dict[str, Any]:
        return {
            "service": self.service,
            "run_id": run_id,
            "injections": [
                {
                    "injection_id": i,
                    "kind": v["kind"],
                    "settings": v["settings"],
                    "applied_at": v["applied_at"],
                }
                for i, v in self.injections.items()
            ],
            "fixes": [
                {"name": n, "applied_at": f["applied_at"]} for n, f in self.active_fixes.items()
            ],
            "config_version": self.config_version,
            "deployments": self.deployments[-KEEP_DEPLOYS:],
        }

    # ------------------------------------------------------------ injections

    async def inject(
        self, operation_id: str, kind: str, settings: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        if kind not in self.kinds:
            raise KnobError(404, "unknown_kind")
        clean = KIND_SETTINGS[kind].model_validate(settings).model_dump()  # ValidationError -> 422
        async with self._lock:
            if operation_id in self.tombstones:
                return 200, {"injection_id": operation_id, "status": "reverted"}
            existing = self.injections.get(operation_id)
            if existing is not None:
                return 200, self._injection_out(operation_id, existing)
            record: dict[str, Any] = {"kind": kind, "settings": clean, "applied_at": _now()}
            version = self._deploy_version(kind, clean)
            if version is not None:
                self._deploy(version)
                record["version"] = version
            self.injections[operation_id] = record
            logger.info(f"admin: injected {kind} ({operation_id}) on {self.service}")
            await self._changed()
            return 201, self._injection_out(operation_id, record)

    async def revert(self, injection_id: str) -> dict[str, Any]:
        async with self._lock:
            record = self.injections.pop(injection_id, None)
            if record is None:
                if injection_id not in self.tombstones:
                    self.tombstones = [*self.tombstones, injection_id][-KEEP_IDS:]
                    await self._changed()
                return {"status": "unknown"}
            self._undeploy(record.get("version"))
            logger.info(f"admin: reverted {record['kind']} ({injection_id}) on {self.service}")
            await self._changed()
            return {"status": "reverted"}

    @staticmethod
    def _deploy_version(kind: str, settings: dict[str, Any]) -> str | None:
        if kind == "f2_bad_deploy":
            return BROKEN_VERSION
        if kind == "d2_innocent_deploy":
            return str(settings["version"])
        return None

    @staticmethod
    def _injection_out(injection_id: str, record: dict[str, Any]) -> dict[str, Any]:
        return {
            "injection_id": injection_id,
            "kind": record["kind"],
            "applied_at": record["applied_at"],
        }

    # ------------------------------------------------------------------ fixes

    async def apply_fix(self, name: str, key: str | None) -> tuple[int, dict[str, Any]]:
        spec = self._fix_spec(name)
        async with self._lock:
            if key is not None and key in self.applied_keys:
                return 200, {"action": name, "status": "already_applied"}
            if name not in self.active_fixes:
                data: dict[str, Any] = {}
                if name == ROLLBACK:
                    if len(self.versions) < 2:
                        raise KnobError(409, "nothing_to_roll_back")
                    data["rolled_from"] = self.versions.pop()
                    self._record_deploy(self.config_version)
                self.active_fixes[name] = {"applied_at": _now(), "data": data}
                logger.info(f"admin: fix {name} applied on {self.service}")
            self._remember(key)
            await self._changed()
        if spec.restarts:
            return 202, {"action": name, "status": "restarting"}
        return 200, {"action": name, "status": "applied"}

    async def undo_fix(self, name: str, key: str | None) -> dict[str, Any]:
        spec = self._fix_spec(name)
        if not spec.reversible:
            raise KnobError(409, "not_reversible")
        # Undo keys live apart from apply keys: an undo sent with the key that applied the fix
        # must still undo it.
        undo_key = None if key is None else f"undo:{key}"
        async with self._lock:
            if undo_key is not None and undo_key in self.applied_keys:
                return {"action": name, "status": "undone"}
            self._remove_fix(name, roll_forward=True)
            self._remember(undo_key)
            await self._changed()
        return {"action": name, "status": "undone"}

    async def clear_fixes(self) -> None:
        """End of run: drop every fix. A rollback is dropped without rolling forward, so the
        service never goes back onto the bad version; the injection's revert finishes the
        cleanup."""
        async with self._lock:
            if not self.active_fixes:
                return
            for name in list(self.active_fixes):
                self._remove_fix(name, roll_forward=False)
            await self._changed()

    def _fix_spec(self, name: str) -> FixSpec:
        spec = self.fixes.get(name)
        if spec is None:
            raise KnobError(404, "unknown_action")
        return spec

    def _remove_fix(self, name: str, *, roll_forward: bool) -> None:
        fix = self.active_fixes.pop(name, None)
        if fix is None:
            return
        rolled_from = fix["data"].get("rolled_from")
        if name == ROLLBACK and rolled_from is not None and roll_forward:
            self._deploy(rolled_from)  # an explicit undo rolls forward again
        logger.info(f"admin: fix {name} cleared on {self.service}")

    def _remember(self, key: str | None) -> None:
        if key is not None:
            self.applied_keys = [*self.applied_keys, key][-KEEP_IDS:]

    # ---------------------------------------------------------------- deploys

    def _deploy(self, version: str) -> None:
        self.versions.append(version)
        self._record_deploy(version)

    def _record_deploy(self, version: str) -> None:
        self.deployments = [*self.deployments, {"version": version, "deployed_at": _now()}][
            -KEEP_DEPLOYS:
        ]
        deploy_logger.info(f"deploy: {self.service} version {version}")

    def _undeploy(self, version: str | None) -> None:
        """Take an injected version back out of the stack, without a deploy log line."""
        if version is None:
            return
        for i in range(len(self.versions) - 1, 0, -1):
            if self.versions[i] == version:
                del self.versions[i]
                break
        rollback = self.active_fixes.get(ROLLBACK)
        if rollback is not None and rollback["data"].get("rolled_from") == version:
            rollback["data"]["rolled_from"] = None  # nothing left to roll forward to

    # ------------------------------------------------------------------ reset

    async def reset(self) -> None:
        async with self._lock:
            self.injections, self.tombstones, self.applied_keys = {}, [], []
            self.active_fixes, self.versions, self.deployments = {}, [BASELINE_VERSION], []
            logger.info(f"admin: {self.service} reset to baseline")
            await self._changed()

    async def _changed(self) -> None:
        self._store.save(
            {
                "injections": self.injections,
                "tombstones": self.tombstones,
                "applied_keys": self.applied_keys,
                "fixes": self.active_fixes,
                "versions": self.versions,
                "deployments": self.deployments,
            }
        )
        if self.on_change is not None:
            await self.on_change()
