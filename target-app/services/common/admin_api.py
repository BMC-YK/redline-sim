"""Private, token-protected admin API mounted by every target service.

Only the control plane calls it. Every request must carry ``X-Admin-Token``
matching the ``ADMIN_TOKEN`` env var; a missing or wrong token gets 401. If
``ADMIN_TOKEN`` is unset the API fails closed and rejects everything.

Endpoints:
    GET    /admin/run-context   -> {"run_id": int | null}
    PUT    /admin/run-context   {"run_id": int} -> {"run_id": int}
    DELETE /admin/run-context   -> {"run_id": null}; also clears this service's fixes

    POST   /admin/injections                 {"operation_id", "kind", "settings"}
    DELETE /admin/injections/{injection_id}
    POST   /admin/actions/{name}             Idempotency-Key header
    POST   /admin/actions/{name}/undo        Idempotency-Key header
    GET    /admin/state
    POST   /admin/reset

``run_id`` is the control plane's run id: an integer from 1 to 2147483647. The full
contract (bodies and status codes) is in the README.
"""

from __future__ import annotations

import hmac
import logging
from collections.abc import Awaitable, Callable
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError

from services.common.knobs import KnobError, Knobs
from services.common.telemetry import MAX_RUN_ID, RunContext

logger = logging.getLogger(__name__)

ADMIN_TOKEN_HEADER = "X-Admin-Token"
# The Gate's key ("action-<id>"): a repeated key is acknowledged without re-applying.
IdempotencyKey = Annotated[str | None, Header(alias="Idempotency-Key")]


class RunContextBody(BaseModel):
    run_id: int = Field(gt=0, le=MAX_RUN_ID, strict=True)


class RunContextOut(BaseModel):
    run_id: int | None


class InjectionBody(BaseModel):
    operation_id: str = Field(min_length=1, max_length=200)
    kind: str = Field(min_length=1, max_length=64)
    settings: dict[str, Any] = Field(default_factory=dict)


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
    service: str,
    admin_token: str | None,
    run_context: RunContext,
    flush: Callable[[], Awaitable[None]] | None = None,
    knobs: Knobs | None = None,
    restart: Callable[[], None] | None = None,
) -> APIRouter:
    """``flush`` sends the pending telemetry window; it runs before the run id changes,
    so that window is reported under the run it belongs to. ``knobs`` adds the fault, fix and
    decoy endpoints; ``restart`` ends the process after a fix that restarts the service."""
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
            if flush is not None:
                await flush()
            run_context.set(body.run_id)
            logger.info(f"admin: run context set to {body.run_id} (was {previous})")
        else:
            logger.info(f"admin: run context already {body.run_id}; no change")
        return RunContextOut(run_id=run_context.run_id)

    @router.delete("/run-context")
    async def clear_run_context() -> RunContextOut:
        previous = run_context.run_id
        if previous is not None:
            if flush is not None:
                await flush()
            run_context.set(None)
            logger.info(f"admin: run context cleared (was {previous})")
        else:
            logger.info("admin: run context already empty; no change")
        if knobs is not None:
            await knobs.clear_fixes()  # fixes are run-scoped
        return RunContextOut(run_id=None)

    if knobs is not None:
        _add_knob_routes(router, knobs, run_context, restart)
    return router


def _error(exc: KnobError) -> JSONResponse:
    return JSONResponse({"error": exc.error}, status_code=exc.status_code)


def _add_knob_routes(
    router: APIRouter,
    knobs: Knobs,
    run_context: RunContext,
    restart: Callable[[], None] | None,
) -> None:
    @router.post("/injections")
    async def inject(body: InjectionBody) -> JSONResponse:
        try:
            code, out = await knobs.inject(body.operation_id, body.kind, body.settings)
        except KnobError as exc:
            return _error(exc)
        except ValidationError as exc:
            return JSONResponse(
                {"error": "invalid_settings", "detail": exc.errors(include_url=False)},
                status_code=422,
            )
        return JSONResponse(out, status_code=code)

    @router.delete("/injections/{injection_id}")
    async def revert(injection_id: str) -> dict[str, Any]:
        return await knobs.revert(injection_id)

    @router.post("/actions/{name}")
    async def apply_fix(
        name: str, background: BackgroundTasks, key: IdempotencyKey = None
    ) -> JSONResponse:
        try:
            code, out = await knobs.apply_fix(name, key)
        except KnobError as exc:
            return _error(exc)
        if code == 202 and restart is not None:
            logger.warning(f"admin: {name} applied; {knobs.service} restarting")
            background.add_task(restart)  # runs after the response is sent
        return JSONResponse(out, status_code=code)

    @router.post("/actions/{name}/undo")
    async def undo_fix(name: str, key: IdempotencyKey = None) -> JSONResponse:
        try:
            return JSONResponse(await knobs.undo_fix(name, key))
        except KnobError as exc:
            return _error(exc)

    @router.get("/state")
    async def get_state() -> dict[str, Any]:
        return knobs.snapshot(run_context.run_id)

    @router.post("/reset")
    async def reset() -> dict[str, str]:
        await knobs.reset()
        return {"status": "reset"}
