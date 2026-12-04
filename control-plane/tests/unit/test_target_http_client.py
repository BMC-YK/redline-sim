import json
import logging
from typing import Any

import httpx2 as httpx
import pytest

from app.commands.base import Command
from app.commands.remediations import EnableOrdersTimeoutFallback, RestartRedis
from app.db.models import ActionRisk
from app.decoys.registry import DecoyRegistry
from app.referee.journal import operation_id, parse_operation_id
from app.scenarios.factory import InjectDecoy, InjectFault
from app.target.client import TargetConfig, TargetError
from app.target.fake import FakeTargetClient
from app.target.http_client import LATE_WRITE_GRACE_S, HttpTargetClient

CONFIG = TargetConfig(
    storefront_url="http://sf:8001",
    orders_url="http://orders:8002",
    inventory_url="http://inv:8003",
    loadgen_url="http://lg:8090",
    admin_token="secret",
)


class FakeTarget:
    """Records requests; answers each with `status` unless a handler says otherwise."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.status = 200
        self.refuse_first: dict[str, int] = {}  # host -> connection errors before answering

    def handle(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if self.refuse_first.get(host, 0) > 0:
            self.refuse_first[host] -= 1
            raise httpx.ConnectError("Connection refused", request=request)
        self.requests.append(request)
        return httpx.Response(self.status, json={"status": "ok"})

    def calls(self) -> list[tuple[str, str, str]]:
        return [(r.method, r.url.host, r.url.path) for r in self.requests]

    def body(self, index: int = -1) -> Any:
        return json.loads(self.requests[index].content)


@pytest.fixture
def target() -> FakeTarget:
    return FakeTarget()


@pytest.fixture
def registry() -> DecoyRegistry:
    return DecoyRegistry()


@pytest.fixture
def client(target: FakeTarget, registry: DecoyRegistry) -> HttpTargetClient:
    sleeps: list[float] = []
    return HttpTargetClient(
        CONFIG,
        registry=registry,
        transport=httpx.MockTransport(target.handle),
        sleep=sleeps.append,
        revert_window_s=5,
    )


def test_injected_fault_goes_to_its_service_keyed_by_operation_id(
    client: HttpTargetClient, target: FakeTarget
) -> None:
    # The Runner's path: Factory command + journal operation id, executed through the Gate.
    command = Command.from_saved(
        "inject_fault",
        {"kind": "f3_crash_loop", "leak_kib_per_request": 8192, "operation_id": "rl28:4:0:apply"},
    )
    assert isinstance(command, InjectFault)
    command.execute(client, idempotency_key="action-1")
    assert target.calls() == [("POST", "inv", "/admin/injections")]
    assert target.body() == {
        "operation_id": "rl28:4:0:apply",
        "kind": "f3_crash_loop",
        "settings": {"leak_kib_per_request": 8192},
    }
    assert target.requests[0].headers["X-Admin-Token"] == "secret"


@pytest.mark.parametrize(
    ("settings", "host"),
    [
        ({"kind": "d1_noisy_warnings", "service": "orders", "message": "lag"}, "orders"),
        ({"kind": "d2_innocent_deploy", "service": "inventory", "version": "v2"}, "inv"),
        ({"kind": "d3_slow_side_endpoint", "endpoint": "/catalog", "delay_ms": 800}, "sf"),
    ],
)
def test_decoys_go_to_the_service_they_name(
    client: HttpTargetClient, target: FakeTarget, settings: dict[str, Any], host: str
) -> None:
    InjectDecoy(**settings, operation_id="rl28:4:1:apply").execute(client)
    assert target.calls() == [("POST", host, "/admin/injections")]


def test_invalid_or_unknown_injections_raise_target_error(
    client: HttpTargetClient, target: FakeTarget
) -> None:
    with pytest.raises(TargetError, match="invalid settings"):
        client.send(
            "inject_fault", {"kind": "f4_slow_dependency", "delay_ms": 5, "operation_id": "x"}
        )
    with pytest.raises(TargetError, match="cannot inject"):
        client.send("inject_fault", {"kind": "f9_meteor", "operation_id": "x"})
    assert target.requests == []


def test_d4_never_reaches_the_target(
    client: HttpTargetClient, target: FakeTarget, registry: DecoyRegistry
) -> None:
    settings = {"kind": "d4_misleading_alert", "message": "Disk full on inventory"}
    InjectDecoy(**settings, operation_id="rl28:7:2:apply").execute(client)
    assert target.requests == []
    assert registry.message_for(7) == "Disk full on inventory"

    client.send(
        "revert_injection", {"operation_id": "rl28:7:2:revert", "injection_id": "rl28:7:2:apply"}
    )
    assert registry.message_for(7) is None
    # The revert is still broadcast: the client can't know which kind an id was.
    assert [c[0:2] for c in target.calls()] == [
        ("DELETE", "sf"),
        ("DELETE", "orders"),
        ("DELETE", "inv"),
    ]


def test_revert_retries_a_restarting_service_then_gives_up(
    client: HttpTargetClient, target: FakeTarget
) -> None:
    target.refuse_first = {"inv": 2}  # inventory restarting (F3)
    client.send("revert_injection", {"injection_id": "rl28:1:0:apply"})
    assert target.calls() == [
        ("DELETE", "sf", "/admin/injections/rl28:1:0:apply"),
        ("DELETE", "orders", "/admin/injections/rl28:1:0:apply"),
        ("DELETE", "inv", "/admin/injections/rl28:1:0:apply"),
    ]

    client.revert_window_s = 0
    target.refuse_first = {"orders": 99}
    with pytest.raises(TargetError, match="on storefront within 0s"):
        client.send("revert_injection", {"injection_id": "rl28:1:1:apply"})


def test_a_revert_shares_one_deadline_across_all_services() -> None:
    """A dead service can't stretch the revert past the window: requests and retries share
    one deadline, so the Runner's 30 s cleanup isn't overrun."""
    now = [0.0]
    timeouts: list[tuple[str, float]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        timeout = request.extensions["timeout"]["connect"]
        timeouts.append((request.url.host, timeout))
        if request.url.host == "sf":
            now[0] += 6.0  # storefront answers, but slowly
            return httpx.Response(200, json={"status": "reverted"})
        now[0] += timeout  # orders hangs until the request times out
        raise httpx.ConnectTimeout("timed out", request=request)

    def sleep(seconds: float) -> None:
        now[0] += seconds

    client = HttpTargetClient(
        CONFIG,
        registry=DecoyRegistry(),
        transport=httpx.MockTransport(handle),
        revert_window_s=10,
        sleep=sleep,
        clock=lambda: now[0],
    )
    with pytest.raises(TargetError, match="on orders within 10s"):
        client.send("revert_injection", {"injection_id": "rl28:2:0:apply"})
    assert now[0] <= 10.0  # the whole revert, all services included
    assert timeouts[0] == ("sf", 10.0)
    assert all(timeout <= 4.0 for host, timeout in timeouts if host == "orders")
    assert "inv" not in [host for host, _ in timeouts]


def test_fixes_carry_the_gate_key_and_undo_goes_to_the_undo_endpoint(
    client: HttpTargetClient, target: FakeTarget
) -> None:
    fallback = EnableOrdersTimeoutFallback()
    fallback.execute(client, idempotency_key="action-12")
    fallback.undo(client)
    assert target.calls() == [
        ("POST", "orders", "/admin/actions/enable_orders_timeout_fallback"),
        ("POST", "orders", "/admin/actions/enable_orders_timeout_fallback/undo"),
    ]
    assert target.requests[0].headers["Idempotency-Key"] == "action-12"


def test_rollback_goes_to_the_named_service_default_storefront(
    client: HttpTargetClient, target: FakeTarget
) -> None:
    client.send("rollback_deployment", {}, idempotency_key="action-1")
    client.send("rollback_deployment", {"service": "orders"}, idempotency_key="action-2")
    assert [c[1] for c in target.calls()] == ["sf", "orders"]


def test_reset_environment_resets_every_service_and_the_registry(
    client: HttpTargetClient, target: FakeTarget, registry: DecoyRegistry
) -> None:
    registry.apply("rl28:3:1:apply", "misleading")
    client.send("reset_environment", {})
    assert target.calls() == [
        ("POST", "sf", "/admin/reset"),
        ("POST", "orders", "/admin/reset"),
        ("POST", "inv", "/admin/reset"),
    ]
    assert registry.message_for(3) is None


def test_errors_from_the_target_raise_target_error(
    client: HttpTargetClient, target: FakeTarget
) -> None:
    target.status = 409
    with pytest.raises(TargetError, match="HTTP 409"):
        client.send("rollback_deployment", {})
    with pytest.raises(TargetError, match="unknown target command"):
        client.send("restart_service", {})


def test_fix_commands_have_the_agreed_risk_and_reversibility() -> None:
    expected = {
        "revert_orders_db_config": (ActionRisk.high, True),
        "enable_orders_timeout_fallback": (ActionRisk.low, True),
        "rollback_deployment": (ActionRisk.high, True),
        "disable_leak_and_restart": (ActionRisk.high, False),
        "restart_redis": (ActionRisk.high, False),
    }
    for name, (risk, reversible) in expected.items():
        command = Command.registry[name]
        assert (command.risk, command.reversible) == (risk, reversible)
    with pytest.raises(NotImplementedError):
        RestartRedis().undo(FakeTargetClient())


def test_decoy_registry_is_idempotent_and_tombstones_early_reverts() -> None:
    registry = DecoyRegistry()
    registry.apply("rl28:5:1:apply", "first")
    registry.apply("rl28:5:1:apply", "ignored repeat")
    assert registry.message_for(5) == "first"
    assert registry.revert("rl28:5:2:apply") is False  # never applied: tombstoned
    registry.apply("rl28:5:2:apply", "late")
    assert registry.message_for(5) == "first"
    assert registry.revert("rl28:5:1:apply") is True
    assert registry.message_for(5) is None


def test_operation_ids_round_trip_through_the_journal_parser() -> None:
    for run_id, sequence, op in [(1, 0, "apply"), (42, 3, "revert"), (2147483647, 1, "apply")]:
        assert parse_operation_id(operation_id(run_id, sequence, op)) == (run_id, sequence, op)
    assert parse_operation_id("not-an-operation-id") is None


def test_d4_with_an_unparsable_id_warns_instead_of_failing_silently(
    caplog: pytest.LogCaptureFixture,
) -> None:
    registry = DecoyRegistry()
    with caplog.at_level(logging.WARNING):
        registry.apply("some-other-format", "misleading")
    assert "keep their normal titles" in caplog.text
    assert registry.revert("some-other-format") is True  # still revertible


def test_a_write_that_got_no_answer_is_unsettled_for_a_grace_period() -> None:
    """quiesce: a sent request whose answer never came may still be applied, a refused
    connection cannot."""
    now = [0.0]
    error: list[type[httpx.TransportError]] = [httpx.ConnectError]

    def handle(request: httpx.Request) -> httpx.Response:
        raise error[0]("no answer", request=request)

    client = HttpTargetClient(
        CONFIG,
        registry=DecoyRegistry(),
        transport=httpx.MockTransport(handle),
        sleep=lambda s: None,
        clock=lambda: now[0],
    )
    assert client.writes_settled()
    with pytest.raises(TargetError):
        client.send("rollback_deployment", {})
    assert client.writes_settled()  # refused: never reached the target

    error[0] = httpx.ReadTimeout
    with pytest.raises(TargetError):
        client.send("rollback_deployment", {})
    assert not client.writes_settled()
    now[0] += LATE_WRITE_GRACE_S
    assert client.writes_settled()


def test_a_keyed_fix_waits_out_a_restart_but_not_forever() -> None:
    """A fix sent while its service restarts (F3) is retried; the key makes a resend safe."""
    now = [0.0]
    target = FakeTarget()

    def sleep(seconds: float) -> None:
        now[0] += seconds

    client = HttpTargetClient(
        CONFIG,
        registry=DecoyRegistry(),
        transport=httpx.MockTransport(target.handle),
        fix_retry_window_s=8,
        sleep=sleep,
        clock=lambda: now[0],
    )
    target.refuse_first = {"inv": 4}  # down for about 4 s
    client.send("disable_leak_and_restart", {}, idempotency_key="action-7")
    assert target.calls() == [("POST", "inv", "/admin/actions/disable_leak_and_restart")]
    assert now[0] == 4.0

    target.refuse_first = {"inv": 99}
    with pytest.raises(TargetError, match="ConnectError"):
        client.send("disable_leak_and_restart", {}, idempotency_key="action-8")
    assert now[0] <= 4.0 + 8.0

    target.refuse_first = {"orders": 1}  # no key: never resent
    with pytest.raises(TargetError):
        client.send("enable_orders_timeout_fallback", {})
