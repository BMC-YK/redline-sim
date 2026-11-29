import importlib

from fastapi.testclient import TestClient


def make_client(monkeypatch, origins: str) -> TestClient:
    monkeypatch.setenv("CORS_ORIGINS", origins)
    import app.config
    import app.main

    importlib.reload(app.config)
    return TestClient(importlib.reload(app.main).app)


def test_allowed_origin_gets_cors_headers(monkeypatch) -> None:
    client = make_client(monkeypatch, "https://redline.web.app, https://redline.firebaseapp.com")
    response = client.get("/health", headers={"Origin": "https://redline.web.app"})
    assert response.headers["access-control-allow-origin"] == "https://redline.web.app"


def test_other_origin_gets_no_cors_headers(monkeypatch) -> None:
    client = make_client(monkeypatch, "https://redline.web.app")
    response = client.get("/health", headers={"Origin": "https://evil.example.com"})
    assert "access-control-allow-origin" not in response.headers


def test_no_origins_configured_by_default(monkeypatch) -> None:
    client = make_client(monkeypatch, "")
    response = client.get("/health", headers={"Origin": "https://redline.web.app"})
    assert "access-control-allow-origin" not in response.headers
