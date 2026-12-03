import asyncio

import pytest

from app.bus.event_bus import EventBus
from app.gate.approval_gate import ApprovalGate
from app.runner.runner import RunnerServices, ScenarioRunner
from app.target.fake import FakeTargetClient


class Referee:
    def __init__(self, calls: list[str], fail: bool = False) -> None:
        self.calls = calls
        self.fail = fail

    async def recovered(self, run_id: int) -> bool:
        return False

    async def quiesce(self, run_id: int) -> bool:
        return True

    async def restore(self, run_id: int, owner: str) -> bool:
        return True

    async def grade(self, run_id: int) -> bool:
        self.calls.append(f"grade {run_id}")
        if self.fail:
            raise RuntimeError("grading failed")
        return True

    async def verify_reset(self, run_id: int | None) -> bool:
        return True


class Traffic:
    async def start(self, run_id: int) -> None: ...

    async def stop(self, run_id: int) -> None: ...


def services(
    calls: list[str], *, grade_fails: bool = False, scribe_fails: bool = False
) -> RunnerServices:
    async def postmortem(run_id: int) -> int:
        calls.append(f"postmortem {run_id}")
        if scribe_fails:
            raise RuntimeError("LLM down")
        return 1

    return RunnerServices(
        ApprovalGate(FakeTargetClient()),
        Traffic(),
        {},
        Referee(calls, grade_fails),
        postmortem=postmortem,
    )


def test_postmortem_is_written_after_grading() -> None:
    calls: list[str] = []
    configured = services(calls)
    asyncio.run(ScenarioRunner(EventBus(), configured)._grade(5, configured))
    assert calls == ["grade 5", "postmortem 5"]


def test_postmortem_is_still_written_when_grading_fails() -> None:
    calls: list[str] = []
    configured = services(calls, grade_fails=True)
    asyncio.run(ScenarioRunner(EventBus(), configured)._grade(5, configured))
    assert calls == ["grade 5", "postmortem 5"]


def test_scribe_failure_is_logged_not_raised(caplog: pytest.LogCaptureFixture) -> None:
    calls: list[str] = []
    configured = services(calls, scribe_fails=True)
    asyncio.run(ScenarioRunner(EventBus(), configured)._grade(5, configured))
    assert calls == ["grade 5", "postmortem 5"]
    assert "Postmortem for run 5 was not written" in caplog.text


def test_runner_without_a_scribe_only_grades() -> None:
    calls: list[str] = []
    configured = services(calls)
    bare = RunnerServices(configured.gate, configured.traffic, {}, configured.referee)
    asyncio.run(ScenarioRunner(EventBus(), bare)._grade(5, bare))
    assert calls == ["grade 5"]
