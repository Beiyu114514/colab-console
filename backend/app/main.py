import asyncio
from contextlib import asynccontextmanager
import logging

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlmodel import Session

from app.api.v1 import auth, files_terminal, observability, projects, runtimes, users
from app.core.config import get_settings
from app.core.db import get_engine, init_db
from app.core.security import bootstrap_initial_admin
from app.providers.base import ColabAPIError
from app.providers.registry import registry
from app.services.monitor import run_monitor_pass
from app.services.runtime_service import seed_demo_data_if_empty
from app.services.token_refresher import run_token_refresh_pass

logger = logging.getLogger(__name__)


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


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    with Session(get_engine()) as session:
        bootstrap_initial_admin(session)
    await seed_demo_data_if_empty()
    tasks = [
        asyncio.create_task(_token_refresh_loop(), name="token-refresh-loop"),
        asyncio.create_task(_monitor_loop(), name="monitor-loop"),
    ]
    try:
        yield
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await registry.aclose()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title="Colab Console Control Plane API",
        version="0.2.0",
        description="BFF control plane for managing, monitoring, and deploying projects on Google Colab API with multi-user RBAC.",
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.allowed_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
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
    app.include_router(files_terminal.router)
    app.include_router(observability.router)
    return app


app = create_app()
