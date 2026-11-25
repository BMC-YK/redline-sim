"""Private, token-protected admin API mounted by every target service.

Only the control plane calls it. Every request must carry ``X-Admin-Token``
matching the ``ADMIN_TOKEN`` env var; a missing or wrong token gets 401. If
``ADMIN_TOKEN`` is unset the API fails closed and rejects everything.

Endpoints (phase 1):
    GET    /admin/run-context   -> {"run_id": str | null}
    PUT    /admin/run-context   {"run_id": str} -> {"run_id": str}
    DELETE /admin/run-context   -> {"run_id": null}
"""

from __future__ import annotations

import hmac
import logging
from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, status
from pydantic import BaseModel, Field

from services.common.telemetry import RunContext

logger = logging.getLogger(__name__)

ADMIN_TOKEN_HEADER = "X-Admin-Token"


class RunContextBody(BaseModel):
    run_id: str = Field(min_length=1, max_length=128)


class RunContextOut(BaseModel):
    run_id: str | None


def admin_token_dependency(expected: str | None) -> Callable[..., Awaitable[None]]:
    """Build a FastAPI dependency that rejects requests without the right admin token."""

    async def dependency(
        x_admin_token: Annotated[str | None, Header(alias=ADMIN_TOKEN_HEADER)] = None,
    ) -> None:
        if (
            not expected
            or x_admin_token is None
            or not hmac.compare_digest(x_admin_token, expected)
        ):
            raise HTTPException(
                status.HTTP_401_UNAUTHORIZED, detail="invalid or missing admin token"
            )

    return dependency


def create_admin_router(
    service: str, admin_token: str | None, run_context: RunContext
) -> APIRouter:
    if not admin_token:
        logger.warning(
            f"{service}: ADMIN_TOKEN is not set; the admin API will reject every request"
        )

    router = APIRouter(
        prefix="/admin", tags=["admin"], dependencies=[Depends(admin_token_dependency(admin_token))]
    )

    @router.get("/run-context")
    async def get_run_context() -> RunContextOut:
        return RunContextOut(run_id=run_context.run_id)

    @router.put("/run-context")
    async def set_run_context(body: RunContextBody) -> RunContextOut:
        previous = run_context.run_id
        if previous != body.run_id:
            run_context.set(body.run_id)
            logger.info(f"admin: run context set to {body.run_id} (was {previous})")
        else:
            logger.info(f"admin: run context already {body.run_id}; no change")
        return RunContextOut(run_id=run_context.run_id)

    @router.delete("/run-context")
    async def clear_run_context() -> RunContextOut:
        previous = run_context.run_id
        if previous is not None:
            run_context.set(None)
            logger.info(f"admin: run context cleared (was {previous})")
        else:
            logger.info("admin: run context already empty; no change")
        return RunContextOut(run_id=None)

    return router
