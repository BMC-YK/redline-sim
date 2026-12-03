from collections.abc import Callable
from typing import Any

import httpx2 as httpx
import pytest

from app.target.client import TargetConfig
from app.target.health_probe import TargetHealthProbe

CONFIG = TargetConfig(
    storefront_url="http://sf:8001",
    orders_url="http://orders:8002",
    inventory_url="http://inv:8003",
    loadgen_url="http://lg:8090",
    admin_token="secret",
)
NAMES = {"sf": "storefront", "orders": "orders", "inv": "inventory"}
CLEAN_STATE = {"injections": [], "fixes": [], "config_version": "v1.0.0"}


class FakeTarget:
    """Every service healthy and at baseline unless a test changes it."""

    def __init__(self) -> None:
        self.health: dict[str, dict[str, Any]] = {
            host: {"service": name, "status": "ok", "dependencies": {"postgres": True}}
            for host, name in NAMES.items()
        }
        self.state: dict[str, dict[str, Any]] = {host: dict(CLEAN_STATE) for host in NAMES}
        self.down: set[str] = set()
        self.tokens: list[str | None] = []
        self.before_each: Callable[[], None] = lambda: None

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.before_each()
        host = request.url.host
        if host in self.down:
            raise httpx.ConnectError("Connection refused", request=request)
        if request.url.path == "/health":
            return httpx.Response(200, json=self.health[host])
        self.tokens.append(request.headers.get("X-Admin-Token"))
        return httpx.Response(200, json=self.state[host])


def probe_for(
    target: FakeTarget, now: list[float], settled: Callable[[], bool] = lambda: True
) -> TargetHealthProbe:
    def sleep(seconds: float) -> None:
        now[0] += seconds

    return TargetHealthProbe(
        CONFIG,
        writes_settled=settled,
        transport=httpx.MockTransport(target.handle),
        window_s=5,
        sleep=sleep,
        clock=lambda: now[0],
    )


def test_a_clean_target_passes_and_every_service_is_reported() -> None:
    target = FakeTarget()
    report = probe_for(target, [0.0]).baseline(1)
    assert report["healthy"] is True
    assert set(report["services"]) == {"storefront", "orders", "inventory"}
    assert report["services"]["orders"] == {
        "status": "ok",
        "dependencies": {"postgres": True},
        "at_baseline": True,
    }
    assert target.tokens == ["secret"] * 3


def test_a_leftover_knob_fails_the_check_after_the_window() -> None:
    target = FakeTarget()
    target.state["inv"]["injections"] = [{"injection_id": "rl28:1:0:apply"}]
    now = [0.0]
    report = probe_for(target, now).baseline(1)
    assert report["healthy"] is False
    assert report["services"]["inventory"]["at_baseline"] is False
    assert report["services"]["orders"]["at_baseline"] is True
    assert now[0] <= 5.0


def test_a_bad_version_or_leftover_fix_is_not_baseline() -> None:
    target = FakeTarget()
    target.state["sf"]["config_version"] = "broken"
    target.state["orders"]["fixes"] = [{"name": "revert_orders_db_config"}]
    services = probe_for(target, [0.0]).baseline(1)["services"]
    assert (services["storefront"]["at_baseline"], services["orders"]["at_baseline"]) == (
        False,
        False,
    )


def test_an_unreachable_service_is_reported_not_raised() -> None:
    target = FakeTarget()
    target.down.add("inv")
    report = probe_for(target, [0.0]).baseline(1)
    assert report["healthy"] is False
    assert report["services"]["inventory"] == {
        "status": "unreachable",
        "dependencies": {},
        "at_baseline": False,
    }


def test_a_service_that_settles_within_the_window_passes() -> None:
    target = FakeTarget()
    target.health["orders"]["status"] = "degraded"
    now = [0.0]

    def settle() -> None:
        if now[0] >= 2.0:
            target.health["orders"]["status"] = "ok"

    target.before_each = settle
    report = probe_for(target, now).baseline(1)
    assert report["healthy"] is True
    assert 2.0 <= now[0] < 5.0


def inject(target: FakeTarget, host: str, kind: str) -> None:
    target.state[host]["injections"] = [{"injection_id": "rl28:1:0:apply", "kind": kind}]


def fix(target: FakeTarget, host: str, name: str) -> None:
    target.state[host]["fixes"] = [{"name": name}]


@pytest.mark.parametrize(
    ("fault_host", "kind", "fix_host", "fix_name"),
    [
        ("orders", "f1_db_failure", "orders", "revert_orders_db_config"),
        ("inv", "f3_crash_loop", "inv", "disable_leak_and_restart"),
        ("inv", "f4_slow_dependency", "orders", "enable_orders_timeout_fallback"),
        ("sf", "f5_cache_outage", "sf", "restart_redis"),
    ],
)
def test_recovered_means_the_fault_is_neutralized_by_its_fix(
    fault_host: str, kind: str, fix_host: str, fix_name: str
) -> None:
    target = FakeTarget()
    inject(target, fault_host, kind)
    assert probe_for(target, [0.0]).recovered(1) is False
    fix(target, fix_host, "some_other_fix")  # a wrong fix does not count
    assert probe_for(target, [0.0]).recovered(1) is False
    fix(target, fix_host, fix_name)
    assert probe_for(target, [0.0]).recovered(1) is True


def test_a_bad_deploy_is_recovered_once_storefront_is_off_the_broken_version() -> None:
    target = FakeTarget()
    inject(target, "sf", "f2_bad_deploy")
    target.state["sf"]["config_version"] = "broken"
    assert probe_for(target, [0.0]).recovered(1) is False
    target.state["sf"]["config_version"] = "v1.0.0"  # rolled back, fault still injected
    fix(target, "sf", "rollback_deployment")
    assert probe_for(target, [0.0]).recovered(1) is True


def test_decoys_do_not_count_against_recovery() -> None:
    target = FakeTarget()
    inject(target, "orders", "d1_noisy_warnings")
    assert probe_for(target, [0.0]).recovered(1) is True


def test_not_recovered_while_a_service_is_down_or_degraded() -> None:
    target = FakeTarget()
    target.health["orders"]["status"] = "degraded"
    now = [0.0]
    assert probe_for(target, now).recovered(1) is False
    assert now[0] <= 5.0
    target.health["orders"]["status"] = "ok"
    target.down.add("inv")  # e.g. restarting after disable_leak_and_restart
    assert probe_for(target, [0.0]).recovered(1) is False


def test_quiescent_waits_for_target_writes_to_settle() -> None:
    now = [0.0]
    assert probe_for(FakeTarget(), now, settled=lambda: now[0] >= 2.0).quiescent(1) is True
    assert 2.0 <= now[0] < 5.0
    now = [0.0]
    assert probe_for(FakeTarget(), now, settled=lambda: False).quiescent(1) is False
    assert now[0] <= 5.0
