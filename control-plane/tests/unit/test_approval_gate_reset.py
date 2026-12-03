from sqlalchemy.orm import Session

from app.gate.approval_gate import ApprovalGate
from app.target.fake import FakeTargetClient


def test_reset_with_no_run_sends_reset_command_to_target() -> None:
    target = FakeTargetClient()
    gate = ApprovalGate(target)

    gate.reset_environment(Session(), None)  # no run: nothing is written to the database

    assert target.received == [("reset_environment", {})]
