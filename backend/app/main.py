import asyncio
from contextlib import asynccontextmanager
import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlmodel import Session

from app.api.v1 import auth, compute_units, files_terminal, observability, projects, recipes, runtimes, users
from app.core.config import get_settings
from app.core.db import get_engine, init_db
from app.core.events import shutdown_background_tasks
from app.core.security import bootstrap_initial_admin, is_allowed_http_csrf
from app.providers.base import ColabAPIError
from app.providers.registry import registry
from app.services.auth_service import restore_persisted_provider_mode
from app.services.compute_units import run_compute_units_poll_pass
from app.services.monitor import run_monitor_pass
from app.services.recipes import recover_stale_recipe_sync_state, run_recipe_auto_sync_pass
from app.services.runtime_service import seed_demo_data_if_empty
from app.services.token_refresher import run_token_refresh_pass

logger = logging.getLogger(__name__)

_UNSAFE_HTTP_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_DEFAULT_MAX_BODY_BYTES = 16 * 1024 * 1024
_UPLOAD_MULTIPART_OVERHEAD_BYTES = 256 * 1024


class _RequestBodyTooLarge(BaseException):
    """Control-flow signal raised by RequestBodySizeLimitMiddleware (bypasses ExceptionMiddleware)."""


def _has_cookie(cookie_headers: list[str], cookie_name: str) -> bool:
    for raw in cookie_headers:
        for part in raw.split(";"):
            if "=" not in part:
                continue
            k, v = part.split("=", 1)
            if k.strip() == cookie_name and v.strip():
                return True
    return False


class CookieCSRFMiddleware:
    """Blocks cross-site state-changing HTTP requests authenticated via session cookie."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http" or scope.get("method", "").upper() not in _UNSAFE_HTTP_METHODS:
            await self.app(scope, receive, send)
            return

        auth_header = ""
        origin = ""
        referer = ""
        sec_fetch_site = ""
        cookie_headers: list[str] = []
        for raw_k, raw_v in scope.get("headers") or ():
            k = raw_k.decode("latin-1").lower()
            v = raw_v.decode("latin-1")
            if k == "authorization" and not auth_header:
                auth_header = v
            elif k == "origin" and not origin:
                origin = v
            elif k == "referer" and not referer:
                referer = v
            elif k == "sec-fetch-site" and not sec_fetch_site:
                sec_fetch_site = v
            elif k == "cookie":
                cookie_headers.append(v)

        # Explicit Bearer token requests are immune to browser cookie CSRF.
        if auth_header.lower().startswith("bearer ") and auth_header[7:].strip():
            await self.app(scope, receive, send)
            return

        settings = get_settings()
        if _has_cookie(cookie_headers, settings.session_cookie_name):
            if not is_allowed_http_csrf(origin, referer, sec_fetch_site):
                resp = JSONResponse(
                    status_code=403,
                    content={"detail": "Cross-site state-changing request rejected by CSRF protection."},
                )
                await resp(scope, receive, send)
                return

        await self.app(scope, receive, send)


class RequestBodySizeLimitMiddleware:
    """Rejects oversized HTTP bodies (incl. pre-auth multipart uploads) before Starlette spools to /tmp."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        settings = get_settings()
        path = scope.get("path") or ""
        if path.endswith("/files/upload"):
            max_upload_mb = max(1, settings.max_upload_size_mb)
            limit = max_upload_mb * 1024 * 1024 + _UPLOAD_MULTIPART_OVERHEAD_BYTES
            err_msg = f"Upload exceeds maximum allowed size of {max_upload_mb} MiB."
        else:
            limit = _DEFAULT_MAX_BODY_BYTES
            err_msg = f"Request body exceeds maximum allowed size of {_DEFAULT_MAX_BODY_BYTES // (1024 * 1024)} MiB."

        for raw_k, raw_v in scope.get("headers") or ():
            if raw_k.decode("latin-1").lower() == "content-length":
                val_str = raw_v.decode("latin-1").strip()
                try:
                    content_length = int(val_str)
                except ValueError:
                    resp = JSONResponse(
                        status_code=400,
                        content={"error": "Invalid Content-Length header.", "reason": "INVALID_CONTENT_LENGTH", "details": None},
                    )
                    await resp(scope, receive, send)
                    return
                if content_length < 0:
                    resp = JSONResponse(
                        status_code=400,
                        content={"error": "Invalid Content-Length header.", "reason": "INVALID_CONTENT_LENGTH", "details": None},
                    )
                    await resp(scope, receive, send)
                    return
                if content_length > limit:
                    resp = JSONResponse(
                        status_code=413,
                        content={"error": err_msg, "reason": "FILE_TOO_LARGE", "details": None},
                    )
                    await resp(scope, receive, send)
                    return
                break

        received = 0
        response_started = False

        async def _limited_receive() -> dict[str, Any]:
            nonlocal received
            message = await receive()
            if message.get("type") == "http.request":
                body = message.get("body") or b""
                received += len(body)
                if received > limit:
                    raise _RequestBodyTooLarge()
            return message

        async def _tracking_send(message: dict[str, Any]) -> None:
            nonlocal response_started
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, _limited_receive, _tracking_send)
        except _RequestBodyTooLarge:
            if not response_started:
                resp = JSONResponse(
                    status_code=413,
                    content={"error": err_msg, "reason": "FILE_TOO_LARGE", "details": None},
                )
                await resp(scope, receive, send)


async def _token_refresh_loop() -> None:
    while True:
        try:
            mode = registry.mode
            await run_token_refresh_pass(registry.get_control(mode), mode)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Unhandled error in background token refresh loop")
        await asyncio.sleep(60)


async def _monitor_loop() -> None:
    settings = get_settings()
    interval = max(3, settings.monitor_interval_seconds)
    while True:
        try:
            await run_monitor_pass()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Unhandled error in background runtime monitor loop")
        await asyncio.sleep(interval)


async def _recipe_sync_loop() -> None:
    while True:
        await asyncio.sleep(60)
        try:
            await run_recipe_auto_sync_pass()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Unhandled error in background recipe auto-sync loop")


async def _compute_units_loop() -> None:
    while True:
        await asyncio.sleep(15)
        try:
            await run_compute_units_poll_pass()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Unhandled error in background compute units poll loop")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    with Session(get_engine()) as session:
        bootstrap_initial_admin(session)
        restore_persisted_provider_mode(session)
        recover_stale_recipe_sync_state(session)
    await seed_demo_data_if_empty()
    tasks = [
        asyncio.create_task(_token_refresh_loop(), name="token-refresh-loop"),
        asyncio.create_task(_monitor_loop(), name="monitor-loop"),
        asyncio.create_task(_recipe_sync_loop(), name="recipe-sync-loop"),
        asyncio.create_task(_compute_units_loop(), name="compute-units-loop"),
    ]
    try:
        yield
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await shutdown_background_tasks()
        await registry.aclose()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title="Colab Console Control Plane API",
        version="0.2.0",
        description="BFF control plane for managing, monitoring, and deploying projects on Google Colab API with multi-user RBAC.",
        lifespan=lifespan,
    )

    # Added LIFO: outermost CORSMiddleware -> CookieCSRFMiddleware -> RequestBodySizeLimitMiddleware -> Router
    app.add_middleware(RequestBodySizeLimitMiddleware)
    app.add_middleware(CookieCSRFMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.allowed_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["Content-Disposition", "X-Auth-Scope"],
    )

    @app.exception_handler(ColabAPIError)
    async def _colab_error_handler(_request: Request, exc: ColabAPIError):
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": exc.message,
                "reason": exc.reason,
                "details": exc.details,
            },
        )

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    app.include_router(users.router)
    app.include_router(auth.router)
    app.include_router(runtimes.router)
    app.include_router(projects.router)
    app.include_router(recipes.router)
    app.include_router(files_terminal.router)
    app.include_router(observability.router)
    app.include_router(compute_units.router)
    return app


app = create_app()
