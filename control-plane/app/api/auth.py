"""Firebase ID-token authentication for user-facing routes."""

import os
from threading import Lock
from typing import Annotated, Any, NoReturn, TypeGuard

import firebase_admin  # type: ignore[import-untyped]
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from firebase_admin import auth
from firebase_admin.exceptions import FirebaseError  # type: ignore[import-untyped]
from google.auth.exceptions import GoogleAuthError
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError

from app.db.models import User
from app.db.session import SessionLocal

bearer = HTTPBearer(auto_error=False)
_app_lock = Lock()


def _unauthorized() -> NoReturn:
    raise HTTPException(401, "Valid sign-in required", headers={"WWW-Authenticate": "Bearer"})


def _verify_token(token: str) -> dict[str, Any]:
    project = os.environ.get("FIREBASE_PROJECT_ID", "").strip()
    if not project or os.environ.get("FIREBASE_AUTH_EMULATOR_HOST"):
        raise HTTPException(503, "Sign-in is unavailable")

    try:
        with _app_lock:
            app_name = f"redline-auth-{project}"
            try:
                app = firebase_admin.get_app(app_name)
            except ValueError:
                app = firebase_admin.initialize_app(
                    options={"projectId": project, "httpTimeout": 5}, name=app_name
                )
    except (FirebaseError, GoogleAuthError, ValueError):
        raise HTTPException(503, "Sign-in is unavailable") from None

    try:
        return auth.verify_id_token(token, app=app)
    except auth.CertificateFetchError:
        raise HTTPException(503, "Sign-in is unavailable") from None
    except (auth.InvalidIdTokenError, TypeError, ValueError):
        _unauthorized()
    except (FirebaseError, GoogleAuthError):
        raise HTTPException(503, "Sign-in is unavailable") from None


def _valid_text(value: object, max_length: int) -> TypeGuard[str]:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and len(value) <= max_length
        and "\x00" not in value
    )


def _provision_user(uid: str, email: str, name: str | None) -> None:
    try:
        with SessionLocal.begin() as db:
            if db.get(User, uid) is not None:
                return
            created = db.scalar(
                insert(User)
                .values(id=uid, email=email, display_name=name)
                .on_conflict_do_nothing()
                .returning(User.id)
            )
            if created is None and db.get(User, uid) is None:
                raise HTTPException(403, "This email is already linked to another user")
    except SQLAlchemyError:
        raise HTTPException(503, "Sign-in is unavailable") from None


def current_user_id(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> str:
    if credentials is None:
        _unauthorized()
    claims = _verify_token(credentials.credentials)
    uid, email, name = claims.get("uid"), claims.get("email"), claims.get("name")
    if (
        not _valid_text(uid, 128)
        or not _valid_text(email, 255)
        or claims.get("email_verified") is not True
    ):
        _unauthorized()
    _provision_user(uid, email.strip(), name if _valid_text(name, 100) else None)
    return uid
