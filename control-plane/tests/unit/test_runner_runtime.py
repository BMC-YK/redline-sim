import asyncio
from contextlib import AsyncExitStack

import pytest
from fastapi.testclient import TestClient

from app.bus.event_bus import EventBus
from app.db.models import Responder
from app.main import _close_after_runner, app
from app.runner.runner import ScenarioRunner


def test_runtime_requires_both_tokens(monkeypatch):
    monkeypatch.setenv("TARGET_ADMIN_TOKEN", "local-admin")
    monkeypatch.delenv("TELEMETRY_SERVICE_TOKEN", raising=False)

    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert app.state.runner.services is None


def test_configured_runtime_has_runbook_and_gate_without_openai(monkeypatch):
    monkeypatch.setenv("TARGET_ADMIN_TOKEN", "local-admin")
    monkeypatch.setenv("TELEMETRY_SERVICE_TOKEN", "local-telemetry")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        services = app.state.runner_services
        assert services is app.state.runner.services
        assert services.gate is app.state.gate
        assert services.gate.require_reservation
        assert list(services.responders) == [Responder.runbook]

    assert not hasattr(app.state, "runner_services")
    assert not hasattr(app.state, "gate")


@pytest.mark.parametrize("url", ["http://:8000", "http://localhost:invalid"])
def test_invalid_endpoint_disables_runner(monkeypatch, url):
    monkeypatch.setenv("TARGET_ADMIN_TOKEN", "local-admin")
    monkeypatch.setenv("TELEMETRY_SERVICE_TOKEN", "local-telemetry")
    monkeypatch.setenv("TARGET_STOREFRONT_URL", url)

    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert app.state.runner.services is None


def test_resource_close_waits_for_late_runner_work():
    async def exercise():
        runner = ScenarioRunner(EventBus(), cleanup_timeout=0)
        release = asyncio.Event()
        closed = asyncio.Event()
        child = asyncio.create_task(release.wait())
        runner._track_child(1, child)
        stack = AsyncExitStack()
        stack.callback(closed.set)

        await runner.shutdown()
        draining = asyncio.create_task(_close_after_runner(runner, stack))
        await asyncio.sleep(0)
        assert not closed.is_set()
        release.set()
        await draining
        assert closed.is_set()

    asyncio.run(exercise())
