"""The 20 s auto-deny (RL-29) keeps running and starts with the app."""

import asyncio
from typing import Any

import pytest
from fastapi.testclient import TestClient

import app.main as main
from app.gate.approval_gate import auto_deny_loop


class NoSession:
    def __enter__(self) -> "NoSession":
        return self

    def __exit__(self, *exc: object) -> None:
        pass

    def commit(self) -> None:
        pass


class FlakyGate:
    """Fails its first sweep, then succeeds."""

    def __init__(self) -> None:
        self.sweeps = 0

    def expire_pending(self, db: Any) -> list[Any]:
        self.sweeps += 1
        if self.sweeps == 1:
            raise RuntimeError("database blipped")
        return []


def test_a_failed_sweep_does_not_stop_auto_deny() -> None:
    gate = FlakyGate()

    async def run() -> None:
        task = asyncio.create_task(auto_deny_loop(gate, NoSession, interval=0))  # type: ignore[arg-type]
        while gate.sweeps < 3:
            await asyncio.sleep(0.01)
        task.cancel()

    asyncio.run(run())
    assert gate.sweeps >= 3


def test_the_app_starts_and_stops_auto_deny_with_its_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []

    async def fake_loop(gate: Any, sessions: Any) -> None:
        events.append(f"started {gate}")
        try:
            await asyncio.Event().wait()
        finally:
            events.append("stopped")

    class Gate:
        require_reservation = False

        def __str__(self) -> str:
            return "the-gate"

    class Services:
        gate = Gate()

    monkeypatch.setattr(main, "auto_deny_loop", fake_loop)
    monkeypatch.setattr(main.app.state, "runner_services", Services(), raising=False)
    with TestClient(main.app):
        pass
    monkeypatch.delattr(main.app.state, "gate", raising=False)
    assert events == ["started the-gate", "stopped"]
