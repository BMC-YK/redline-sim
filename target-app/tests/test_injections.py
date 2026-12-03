"""The fault/fix/decoy admin contract (README → Admin API), exercised on the orders service."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import httpx
import pytest

from services.common.knobs import BASELINE_VERSION, Knobs
from services.common.state_file import JsonStateFile
from tests.helpers import ADMIN_HEADERS

pytestmark = pytest.mark.asyncio


async def inject(
    client: httpx.AsyncClient, operation_id: str, kind: str, settings: dict[str, Any]
) -> httpx.Response:
    body = {"operation_id": operation_id, "kind": kind, "settings": settings}
    return await client.post("/admin/injections", json=body, headers=ADMIN_HEADERS)


async def state(client: httpx.AsyncClient) -> dict[str, Any]:
    response = await client.get("/admin/state", headers=ADMIN_HEADERS)
    assert response.status_code == 200
    data: dict[str, Any] = response.json()
    return data


async def action(
    client: httpx.AsyncClient, name: str, key: str | None = None, undo: bool = False
) -> httpx.Response:
    headers = {**ADMIN_HEADERS, **({"Idempotency-Key": key} if key else {})}
    path = f"/admin/actions/{name}/undo" if undo else f"/admin/actions/{name}"
    return await client.post(path, json={}, headers=headers)


async def test_every_knob_endpoint_needs_the_admin_token(orders: httpx.AsyncClient) -> None:
    for method, path in [
        ("POST", "/admin/injections"),
        ("DELETE", "/admin/injections/x"),
        ("POST", "/admin/actions/revert_orders_db_config"),
        ("GET", "/admin/state"),
        ("POST", "/admin/reset"),
    ]:
        assert (await orders.request(method, path)).status_code == 401


async def test_apply_is_idempotent_and_revert_is_safe_to_repeat(
    orders: httpx.AsyncClient,
) -> None:
    first = await inject(orders, "op-1", "d1_noisy_warnings", {"service": "orders", "message": "x"})
    assert first.status_code == 201
    assert first.json()["injection_id"] == "op-1"
    again = await inject(orders, "op-1", "d1_noisy_warnings", {"service": "orders", "message": "x"})
    assert (again.status_code, again.json()) == (200, first.json())
    assert [i["injection_id"] for i in (await state(orders))["injections"]] == ["op-1"]

    revert = await orders.delete("/admin/injections/op-1", headers=ADMIN_HEADERS)
    assert revert.json() == {"status": "reverted"}
    revert = await orders.delete("/admin/injections/op-1", headers=ADMIN_HEADERS)
    assert (revert.status_code, revert.json()) == (200, {"status": "unknown"})
    assert (await state(orders))["injections"] == []


async def test_a_revert_that_arrives_first_blocks_the_late_apply(
    orders: httpx.AsyncClient,
) -> None:
    revert = await orders.delete("/admin/injections/op-late", headers=ADMIN_HEADERS)
    assert revert.json() == {"status": "unknown"}
    late = await inject(orders, "op-late", "f1_db_failure", {"pool_size": 1})
    assert (late.status_code, late.json()) == (
        200,
        {"injection_id": "op-late", "status": "reverted"},
    )
    assert (await state(orders))["injections"] == []


async def test_unknown_kind_is_404_and_bad_settings_are_422(orders: httpx.AsyncClient) -> None:
    unknown = await inject(orders, "op-2", "f3_crash_loop", {"leak_kib_per_request": 8})
    assert (unknown.status_code, unknown.json()) == (404, {"error": "unknown_kind"})
    bad = await inject(orders, "op-3", "f1_db_failure", {"pool_size": 5})
    assert bad.status_code == 422
    assert (await state(orders))["injections"] == []


async def test_actions_are_idempotent_undoable_and_run_scoped(orders: httpx.AsyncClient) -> None:
    applied = await action(orders, "enable_orders_timeout_fallback", key="action-1")
    assert applied.json() == {"action": "enable_orders_timeout_fallback", "status": "applied"}
    repeat = await action(orders, "enable_orders_timeout_fallback", key="action-1")
    assert repeat.json()["status"] == "already_applied"
    assert [f["name"] for f in (await state(orders))["fixes"]] == ["enable_orders_timeout_fallback"]

    undone = await action(orders, "enable_orders_timeout_fallback", undo=True)
    assert undone.json() == {"action": "enable_orders_timeout_fallback", "status": "undone"}
    assert (await state(orders))["fixes"] == []

    # Fixes are run-scoped: clearing the run context clears them.
    await action(orders, "revert_orders_db_config", key="action-2")
    await orders.put("/admin/run-context", json={"run_id": 3}, headers=ADMIN_HEADERS)
    await orders.delete("/admin/run-context", headers=ADMIN_HEADERS)
    assert (await state(orders))["fixes"] == []

    missing = await action(orders, "restart_redis", key="action-3")
    assert (missing.status_code, missing.json()) == (404, {"error": "unknown_action"})


async def test_non_reversible_fix_cannot_be_undone(storefront: httpx.AsyncClient) -> None:
    await action(storefront, "restart_redis", key="action-9")
    undo = await action(storefront, "restart_redis", undo=True)
    assert (undo.status_code, undo.json()) == (409, {"error": "not_reversible"})


async def test_deploys_roll_back_and_forward(
    orders: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    nothing = await action(orders, "rollback_deployment", key="action-4")
    assert (nothing.status_code, nothing.json()) == (409, {"error": "nothing_to_roll_back"})

    with caplog.at_level(logging.INFO):
        settings = {"service": "orders", "version": "v2.3.1"}
        await inject(orders, "op-d2", "d2_innocent_deploy", settings)
    assert "deploy: orders version v2.3.1" in caplog.text
    assert (await state(orders))["config_version"] == "v2.3.1"

    await action(orders, "rollback_deployment", key="action-5")
    after = await state(orders)
    assert after["config_version"] == BASELINE_VERSION
    assert [d["version"] for d in after["deployments"]] == ["v2.3.1", BASELINE_VERSION]

    await action(orders, "rollback_deployment", undo=True)
    assert (await state(orders))["config_version"] == "v2.3.1"

    await orders.delete("/admin/injections/op-d2", headers=ADMIN_HEADERS)
    assert (await state(orders))["config_version"] == BASELINE_VERSION


async def test_reset_clears_everything(orders: httpx.AsyncClient) -> None:
    await inject(orders, "op-5", "d2_innocent_deploy", {"service": "orders", "version": "v9"})
    await action(orders, "revert_orders_db_config", key="action-6")
    await orders.delete("/admin/injections/never-applied", headers=ADMIN_HEADERS)
    assert (await orders.post("/admin/reset", headers=ADMIN_HEADERS)).json() == {"status": "reset"}
    after = await state(orders)
    assert (after["injections"], after["fixes"], after["deployments"]) == ([], [], [])
    assert after["config_version"] == BASELINE_VERSION
    # The tombstone is gone too, so that id can be applied now.
    assert (
        await inject(orders, "never-applied", "f1_db_failure", {"pool_size": 1})
    ).status_code == (201)


async def test_knob_state_survives_a_restart(tmp_path: Path) -> None:
    store = JsonStateFile(tmp_path / "orders-knobs.json")
    knobs = Knobs("orders", store, ("f1_db_failure",), {})
    await knobs.inject("op-9", "f1_db_failure", {"pool_size": 1})
    await knobs.revert("op-gone")

    reloaded = Knobs(
        "orders", JsonStateFile(tmp_path / "orders-knobs.json"), ("f1_db_failure",), {}
    )
    assert reloaded.active("f1_db_failure") == {"pool_size": 1}
    assert reloaded.tombstones == ["op-gone"]


async def test_undo_with_the_key_that_applied_the_fix_still_undoes_it(
    orders: httpx.AsyncClient,
) -> None:
    await action(orders, "enable_orders_timeout_fallback", key="action-20")
    headers = {**ADMIN_HEADERS, "Idempotency-Key": "action-20"}  # same key as the apply
    undo = await orders.post(
        "/admin/actions/enable_orders_timeout_fallback/undo", json={}, headers=headers
    )
    assert undo.json()["status"] == "undone"
    assert (await state(orders))["fixes"] == []
    # A repeated undo with that key is acknowledged without doing anything again.
    await action(orders, "enable_orders_timeout_fallback", key="action-21")
    again = await orders.post(
        "/admin/actions/enable_orders_timeout_fallback/undo", json={}, headers=headers
    )
    assert again.json()["status"] == "undone"
    assert [f["name"] for f in (await state(orders))["fixes"]] == ["enable_orders_timeout_fallback"]


async def test_run_end_drops_a_rollback_without_redeploying_the_bad_version(
    storefront: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    await inject(storefront, "op-f2", "f2_bad_deploy", {"config_version": "broken"})
    await action(storefront, "rollback_deployment", key="action-22")
    assert (await state(storefront))["config_version"] == BASELINE_VERSION

    await storefront.put("/admin/run-context", json={"run_id": 5}, headers=ADMIN_HEADERS)
    caplog.clear()  # only what run end logs
    with caplog.at_level(logging.INFO):
        await storefront.delete("/admin/run-context", headers=ADMIN_HEADERS)
    after = await state(storefront)
    assert (after["fixes"], after["config_version"]) == ([], BASELINE_VERSION)
    assert "deploy: storefront version broken" not in caplog.text
    assert (
        await storefront.post("/checkout", json={"items": [{"sku": "SKU-1001", "qty": 1}]})
    ).status_code == 201

    # The injection's revert then finds nothing left to undo, and the version stays at baseline.
    await storefront.delete("/admin/injections/op-f2", headers=ADMIN_HEADERS)
    assert (await state(storefront))["config_version"] == BASELINE_VERSION
