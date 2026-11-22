"""Who is calling the API.

Placeholder until the Firebase sign-in ticket: it already rejects requests
without a Bearer token (401), but verifying the token is not implemented, so
any real request with a token gets 501. Tests replace `current_user_id`
with `app.dependency_overrides`.
"""

from typing import Annotated

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

bearer = HTTPBearer(auto_error=False)


def current_user_id(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> str:
    if credentials is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "sign-in required")
    # TODO(auth ticket): verify credentials.credentials with Firebase Admin and
    # return the token's uid (and make sure that user exists in the users table).
    raise HTTPException(status.HTTP_501_NOT_IMPLEMENTED, "token verification not implemented")
