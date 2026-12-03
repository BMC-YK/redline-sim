import pytest

from app.target.client import TargetConfig


def test_reads_the_env_vars_deploy_sets(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in {
        "TARGET_STOREFRONT_URL": "http://10.0.0.2:8001",
        "TARGET_ORDERS_URL": "http://10.0.0.2:8002",
        "TARGET_INVENTORY_URL": "http://10.0.0.2:8003",
        "TARGET_LOADGEN_URL": "http://10.0.0.2:8090",
        "TARGET_ADMIN_TOKEN": "secret",
    }.items():
        monkeypatch.setenv(name, value)
    assert TargetConfig.from_env() == TargetConfig(
        storefront_url="http://10.0.0.2:8001",
        orders_url="http://10.0.0.2:8002",
        inventory_url="http://10.0.0.2:8003",
        loadgen_url="http://10.0.0.2:8090",
        admin_token="secret",
    )


def test_defaults_point_at_the_local_target_stack(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("STOREFRONT", "ORDERS", "INVENTORY", "LOADGEN"):
        monkeypatch.delenv(f"TARGET_{name}_URL", raising=False)
    monkeypatch.delenv("TARGET_ADMIN_TOKEN", raising=False)
    config = TargetConfig.from_env()
    assert config.orders_url == "http://localhost:8002"
    assert config.admin_token == ""
