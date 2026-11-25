import pytest

from app.commands.base import Command
from app.db.models import ActionRisk
from app.target.client import TargetError
from app.target.fake import FakeTargetClient


class RestartService(Command):
    name = "restart_service"
    risk = ActionRisk.low


def test_execute_sends_name_and_settings_to_target() -> None:
    target = FakeTargetClient()
    RestartService(service="orders").execute(target)
    assert target.received == [("restart_service", {"service": "orders"})]


def test_fake_target_can_be_made_to_fail() -> None:
    target = FakeTargetClient()
    target.fail_with = TargetError("admin API down")
    with pytest.raises(TargetError):
        RestartService(service="orders").execute(target)
    assert target.received == []


def test_undo_not_supported_by_default() -> None:
    with pytest.raises(NotImplementedError):
        RestartService().undo(FakeTargetClient())


def test_subclass_without_risk_is_rejected() -> None:
    with pytest.raises(TypeError, match="risk"):

        class Broken(Command):
            name = "broken"


def test_fake_target_applies_each_idempotency_key_once() -> None:
    target = FakeTargetClient()
    RestartService(service="orders").execute(target, idempotency_key="action-1")
    RestartService(service="orders").execute(target, idempotency_key="action-1")
    RestartService(service="orders").execute(target, idempotency_key="action-2")

    assert target.attempts == 3
    assert target.commands == ["restart_service", "restart_service"]  # action-1 once, action-2 once
