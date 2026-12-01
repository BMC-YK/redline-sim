from app.gate.approval_gate import ApprovalGate
from app.target.fake import FakeTargetClient


def test_reset_environment_sends_reset_command_to_target() -> None:
    target = FakeTargetClient()
    gate = ApprovalGate(target)

    gate.reset_environment()

    assert target.received == [("reset_environment", {})]
