"""Fault injection interface (T-4): one injector class per fault or decoy kind.

An injector knows its ``kind``, which target service serves it, and how to validate its
settings (the scenario spec's models). ``inject`` turns the knob on through the target's admin
API, keyed by the journal's ``operation_id``; ``revert`` turns it off by that id. Both are
safe to repeat: the target applies an id at most once and ignores unknown ids.
"""

from __future__ import annotations

from abc import ABC
from collections.abc import Mapping
from typing import Any, ClassVar, Protocol

from pydantic import BaseModel


class AdminApi(Protocol):
    """What an injector needs from the HTTP target client."""

    def post(self, service: str, path: str, body: dict[str, Any]) -> dict[str, Any]: ...

    def revert_everywhere(self, injection_id: str) -> None: ...


class Injector(ABC):
    kind: ClassVar[str]
    settings_model: ClassVar[type[BaseModel]]  # from app.scenarios.spec, includes `kind`
    service: ClassVar[str | None] = None  # None: the settings name it (D1, D2)

    def validate(self, settings: dict[str, Any]) -> dict[str, Any]:
        """Check the settings against the spec; return them without ``kind``."""
        model = self.settings_model.model_validate({"kind": self.kind, **settings})
        return model.model_dump(mode="json", exclude={"kind"})

    def target_service(self, settings: dict[str, Any]) -> str:
        return self.service or str(settings["service"])

    def inject(self, admin: AdminApi, operation_id: str, settings: dict[str, Any]) -> None:
        body = {"operation_id": operation_id, "kind": self.kind, "settings": settings}
        admin.post(self.target_service(settings), "/admin/injections", body)

    def revert(self, admin: AdminApi, injection_id: str) -> None:
        admin.revert_everywhere(injection_id)


TargetStates = Mapping[str, Mapping[str, Any]]  # each service's GET /admin/state, by name


class FaultInjector(Injector):
    """A fault's injector; each fault lives on one fixed service."""

    service: ClassVar[str]
    fix: ClassVar[tuple[str, str]]  # (service, fix name) that neutralizes it on the target

    def in_effect(self, states: TargetStates) -> bool:
        """Is this fault still hurting the target? Mirrors how the target services read their
        knobs: the fault is active and its fix is not applied."""
        active = any(i["kind"] == self.kind for i in states[self.service].get("injections", []))
        service, fix = self.fix
        return active and fix not in {f["name"] for f in states[service].get("fixes", [])}
