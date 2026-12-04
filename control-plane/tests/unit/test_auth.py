from typing import Annotated
from unittest.mock import Mock

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from firebase_admin import auth as firebase_auth  # type: ignore[import-untyped]

from app.api import auth

app = FastAPI()


@app.get("/owner")
def owner(uid: Annotated[str, Depends(auth.current_user_id)]) -> dict[str, str]:
    return {"uid": uid}


@pytest.fixture
def verify(monkeypatch: pytest.MonkeyPatch) -> Mock:
    monkeypatch.setenv("FIREBASE_PROJECT_ID", "test-project")
    monkeypatch.delenv("FIREBASE_AUTH_EMULATOR_HOST", raising=False)
    monkeypatch.setattr(auth.firebase_admin, "get_app", Mock(return_value=object()))
    verifier = Mock(
        return_value={"uid": "123", "email": "owner@example.invalid", "email_verified": True}
    )
    monkeypatch.setattr(firebase_auth, "verify_id_token", verifier)
    return verifier


def test_missing_bearer_token(verify: Mock) -> None:
    with TestClient(app) as client:
        response = client.get("/owner")
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    verify.assert_not_called()


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (firebase_auth.InvalidIdTokenError("invalid"), 401),
        (firebase_auth.ExpiredIdTokenError("expired", None), 401),
        (firebase_auth.CertificateFetchError("unavailable", ValueError()), 503),
        (TypeError("private malformed token detail"), 401),
    ],
)
def test_verifier_errors(verify: Mock, error: Exception, status: int) -> None:
    verify.side_effect = error
    with TestClient(app) as client:
        response = client.get("/owner", headers={"Authorization": "Bearer fake-token"})
    assert response.status_code == status
    assert "private" not in response.text


def test_verified_user_is_provisioned(verify: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
    provision = Mock()
    monkeypatch.setattr(auth, "_provision_user", provision)
    with TestClient(app) as client:
        response = client.get("/owner", headers={"Authorization": "Bearer fake-token"})
    assert response.status_code == 200
    assert response.json() == {"uid": "123"}
    provision.assert_called_once_with("123", "owner@example.invalid", None)


@pytest.mark.parametrize(
    ("key", "value"), [("uid", ""), ("uid", "x" * 129), ("email", "\x00"), ("email_verified", 1)]
)
def test_invalid_identity_claims(
    verify: Mock, monkeypatch: pytest.MonkeyPatch, key: str, value: object
) -> None:
    verify.return_value[key] = value
    provision = Mock()
    monkeypatch.setattr(auth, "_provision_user", provision)
    with TestClient(app) as client:
        response = client.get("/owner", headers={"Authorization": "Bearer fake-token"})
    assert response.status_code == 401
    provision.assert_not_called()


def test_auth_emulator_is_rejected(verify: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FIREBASE_AUTH_EMULATOR_HOST", "localhost:9099")
    with TestClient(app) as client:
        response = client.get("/owner", headers={"Authorization": "Bearer fake-token"})
    assert response.status_code == 503
    verify.assert_not_called()


def test_missing_project_fails_closed(verify: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FIREBASE_PROJECT_ID")
    with TestClient(app) as client:
        response = client.get("/owner", headers={"Authorization": "Bearer fake-token"})
    assert response.status_code == 503
    verify.assert_not_called()
