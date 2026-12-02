from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.api.ingest import IngestPayload, router
from app.bus.events import ConfigSnapshot
from app.commands.base import Command
from app.commands.remediations import REMEDIATION_COMMANDS
from app.db.models import ActionRisk
from app.responders.tools import ResponderTools
from app.scenarios.factory import InjectDecoy, InjectFault


@pytest.mark.parametrize("field", ["connection_string", "api_key", "password", "DATABASE_URL"])
def test_config_rejects_unexpected_fields(field: str) -> None:
    with pytest.raises(ValidationError, match="Extra inputs"):
        ConfigSnapshot.model_validate({"kind": "config", "values": {field: "secret"}})


def test_config_preserves_only_supplied_allowlisted_values() -> None:
    values = {"pool_size": 1, "timeout_ms": 1000, "fallback": False, "fallback_enabled": True}
    snapshot = ConfigSnapshot.model_validate({"kind": "config", "values": values})
    assert snapshot.model_dump()["values"] == values
    assert ConfigSnapshot(kind="config", values={}).model_dump()["values"] == {}


@pytest.mark.parametrize(
    "values", [{"pool_size": True}, {"fallback": "secret"}, {"timeout_ms": {"api_key": "secret"}}]
)
def test_config_values_are_typed(values: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        ConfigSnapshot.model_validate({"kind": "config", "values": values})


@pytest.mark.parametrize(
    "values",
    [
        {"pool\x00_size": 1},
        {"fallback": "bad\x00value"},
        {"pool_size": [{"nested\x00key": "value"}]},
        {"pool_size": [{"nested": ["value\x00"]}]},
    ],
)
def test_nested_nul_returns_422_before_persistence(
    values: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TELEMETRY_SERVICE_TOKEN", "test-token")
    app = FastAPI()
    app.include_router(router)
    app.state.telemetry = MagicMock(ingest=AsyncMock())
    body = {
        "run_id": 1,
        "service": "orders",
        "data": {
            "kind": "log",
            "level": "info",
            "message": "Config",
            "context": {
                "kind": "config",
                "values": values,
            },
        },
    }
    # Verify the recursive guard itself, rather than merely relying on schema rejection.
    with pytest.raises(ValidationError, match="NUL"):
        IngestPayload.model_validate(body)
    with TestClient(app) as client:
        response = client.post("/ingest", headers={"Authorization": "Bearer test-token"}, json=body)
    assert response.status_code == 422
    app.state.telemetry.ingest.assert_not_called()


def test_nul_guard_covers_other_telemetry_strings() -> None:
    with pytest.raises(ValidationError, match="NUL"):
        IngestPayload.model_validate(
            {
                "run_id": 1,
                "service": "orders",
                "data": {
                    "kind": "log",
                    "level": "info",
                    "message": "Deployment",
                    "context": {"kind": "deploy", "version": "v2\x00"},
                },
            }
        )


@pytest.mark.parametrize(
    "command", [InjectFault(kind="f1_db_failure"), InjectDecoy(kind="d1_noisy_warnings")]
)
def test_injections_rejected_before_opening_transaction(command: Command) -> None:
    gate, sessions = MagicMock(), MagicMock()
    tools = ResponderTools(1, gate, sessions)
    with pytest.raises(ValueError, match="only propose remediation"):
        tools.propose_action(command)
    sessions.begin.assert_not_called()
    gate.submit.assert_not_called()


@pytest.mark.parametrize("command_type", REMEDIATION_COMMANDS)
def test_remediation_commands_are_forwarded_to_gate(command_type: type[Command]) -> None:
    gate, sessions = MagicMock(), MagicMock()
    gate.submit.return_value = MagicMock(
        id=3, command=command_type.name, risk=command_type.risk, status=MagicMock(value="pending")
    )
    tools = ResponderTools(1, gate, sessions)
    command = command_type()
    result = tools.propose_action(command, reasoning="Observed evidence")
    assert result["id"] == 3 and result["command"] == command_type.name
    assert gate.submit.call_args.args[2] is command


def test_name_spoof_is_not_a_remediation() -> None:
    original = Command.registry["revert_orders_db_config"]
    try:

        class Spoof(Command):
            name = "revert_orders_db_config"
            risk = ActionRisk.low

        with pytest.raises(ValueError, match="only propose remediation"):
            ResponderTools(1, MagicMock(), MagicMock()).propose_action(Spoof())
    finally:
        Command.registry["revert_orders_db_config"] = original
