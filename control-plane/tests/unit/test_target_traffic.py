import asyncio
import json

import httpx2 as httpx
import pytest

from app.runner.runner import Traffic
from app.target.client import TargetConfig, TargetError
from app.target.traffic import HttpTraffic

CONFIG = TargetConfig(
    storefront_url="http://sf:8001",
    orders_url="http://orders:8002",
    inventory_url="http://inv:8003",
    loadgen_url="http://lg:8090",
    admin_token="secret",
)


class FakeTarget:
    def __init__(self, in_flight: list[int] | None = None, status: int = 200) -> None:
        self.calls: list[tuple[str, str, str, object]] = []
        self.in_flight = in_flight or [0]  # successive /status answers
        self.status = status

    async def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, request.url.host, request.url.path, body))
        assert request.headers["X-Admin-Token"] == "secret"
        if request.url.path == "/status":
            return httpx.Response(200, json={"in_flight": self.in_flight.pop(0)})
        return httpx.Response(self.status, json={})


def traffic(target: FakeTarget, drain_timeout_s: float = 15) -> HttpTraffic:
    return HttpTraffic(
        CONFIG,
        transport=httpx.MockTransport(target.handle),
        drain_timeout_s=drain_timeout_s,
        poll_s=0,
    )


def test_matches_the_runner_protocol() -> None:
    impl: Traffic = traffic(FakeTarget())
    assert impl is not None


def test_start_sets_the_run_context_then_resumes_load() -> None:
    target = FakeTarget()
    asyncio.run(traffic(target).start(7))
    assert [c[:3] for c in target.calls] == [
        ("PUT", "sf", "/admin/run-context"),
        ("PUT", "orders", "/admin/run-context"),
        ("PUT", "inv", "/admin/run-context"),
        ("POST", "lg", "/resume"),
    ]
    assert {c[3]["run_id"] for c in target.calls[:3]} == {7}  # type: ignore[index]


def test_stop_pauses_drains_then_clears_the_run_context() -> None:
    target = FakeTarget(in_flight=[3, 1, 0])
    asyncio.run(traffic(target).stop(7))
    assert [c[:3] for c in target.calls] == [
        ("POST", "lg", "/pause"),
        ("GET", "lg", "/status"),
        ("GET", "lg", "/status"),
        ("GET", "lg", "/status"),
        ("DELETE", "sf", "/admin/run-context"),
        ("DELETE", "orders", "/admin/run-context"),
        ("DELETE", "inv", "/admin/run-context"),
    ]


def test_stop_still_clears_when_draining_times_out() -> None:
    target = FakeTarget(in_flight=[5, 5, 5, 5])
    asyncio.run(traffic(target, drain_timeout_s=0).stop(7))
    assert target.calls[-1][:2] == ("DELETE", "inv")


def test_target_errors_raise_target_error() -> None:
    with pytest.raises(TargetError, match="HTTP 401"):
        asyncio.run(traffic(FakeTarget(status=401)).start(7))


def test_clearing_the_run_context_waits_for_a_restarting_service() -> None:
    target = FakeTarget(in_flight=[0, 0])  # one drain check per stop
    refused = [2]

    async def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "inv" and refused[0] > 0:
            refused[0] -= 1
            raise httpx.ConnectError("Connection refused", request=request)
        return await target.handle(request)

    impl = HttpTraffic(CONFIG, transport=httpx.MockTransport(handle), poll_s=0)
    asyncio.run(impl.stop(7))
    assert ("DELETE", "inv", "/admin/run-context") in [c[:3] for c in target.calls]

    refused[0] = 99
    impl.run_context_window_s = 0
    with pytest.raises(TargetError, match="ConnectError"):
        asyncio.run(impl.stop(7))
