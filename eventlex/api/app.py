"""The eventlex REST API — a FastAPI app factory.

``eventlex api serve`` (eventlex.cli) runs ``uvicorn eventlex.api.app:create_app --factory``.
Routes are mounted under ``/ontology/*``, ``/registry/*``, ``/health``, and ``/me``.
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from eventlex import db
from eventlex.api import (
    routes_assets,
    routes_bindings,
    routes_catalog,
    routes_discovery,
    routes_proposals,
    routes_registry,
)
from eventlex.api.auth import CurrentUser, assert_safe_to_start, get_current_user
from eventlex.logging import get_logger
from eventlex.sources import configure_from_env, registered

log = get_logger(__name__)


class JsonServerErrors:
    """Turn unhandled exceptions into JSON 500s that carry CORS headers.

    Starlette sends unhandled exceptions to ServerErrorMiddleware, which sits OUTSIDE
    CORSMiddleware — its plain 500 has no CORS headers, so a cross-origin caller can't read the
    body and every server error surfaces as an opaque failed-fetch. An
    ``@app.exception_handler(Exception)`` would not help: Starlette routes that to
    ServerErrorMiddleware too. This has to be a middleware INSIDE the CORS layer, i.e. added
    BEFORE CORSMiddleware (the last-added middleware is outermost).
    """

    def __init__(self, app: FastAPI) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = False

        async def _send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, _send)
        except Exception:
            if started:
                # Mid-stream failure: headers already sent, nothing sane to emit.
                raise
            log.exception("unhandled error", extra={"action": f"{scope.get('method')} {scope.get('path')}"})
            response = JSONResponse({"detail": "internal server error"}, status_code=500)
            await response(scope, receive, send)


def _cors_origins() -> list[str]:
    raw = os.environ.get("EVENTLEX_API_CORS_ORIGINS", "")
    return [o.strip() for o in raw.split(",") if o.strip()]


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    if not registered() and os.environ.get("EVENTLEX_SOURCES"):
        try:
            configure_from_env()
        except Exception as e:  # noqa: BLE001 — keep read-only API/UI available if one source is misconfigured
            log.warning("source adapter setup failed at startup", extra={"error": f"{type(e).__name__}: {e}"})
    try:
        yield
    finally:
        await db.close_pool()


def create_app() -> FastAPI:
    assert_safe_to_start()

    app = FastAPI(title="eventlex API", version="0.1.0", lifespan=_lifespan)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/me")
    async def me(user: CurrentUser = Depends(get_current_user)) -> dict[str, str]:  # noqa: B008
        """Who the API thinks you are and what you may do — the UI reads this once at start-up."""
        return {"email": user.email, "role": user.role}

    for router in (
        routes_assets.router,
        routes_bindings.router,
        routes_catalog.router,
        routes_proposals.router,
        routes_discovery.router,
        routes_registry.router,
    ):
        app.include_router(router)

    # JsonServerErrors must be added before CORSMiddleware (outermost-added = outermost-running is
    # backwards for Starlette: the LAST add_middleware call becomes the OUTERMOST layer, so adding
    # CORS after this puts CORS outside it — inside the try/except above).
    app.add_middleware(JsonServerErrors)
    origins = _cors_origins()
    if origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_methods=["*"],
            allow_headers=["Authorization", "Content-Type"],
        )
    return app
