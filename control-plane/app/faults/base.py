"""Fault injection interface (T-4): one injector class per fault or decoy kind.

An injector knows its ``kind``, which target service serves it, and how to validate its
settings (the scenario spec's models). ``inject`` turns the knob on through the target's admin
API, keyed by the journal's ``operation_id``; ``revert`` turns it off by that id. Both are
safe to repeat: the target applies an id at most once and ignores unknown ids.
"""

from __future__ import annotations

from abc import ABC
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


class FaultInjector(Injector):
    """A fault's injector; each fault lives on one fixed service."""
