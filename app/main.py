"""Application factory + lifespan (schema, seed, crash recovery, background sweeper)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from starlette.concurrency import run_in_threadpool

from app.cleanup import sweeper_loop
from app.config import Settings
from app.context import AppContext
from app.db import create_schema, make_engine, make_session_factory
from app.recovery import recover_on_startup
from app.routes import files, tenants, transfers
from app.seed import seed_tenants
from app.storage.local import LocalStorage

log = logging.getLogger("imdx")
_UI_FILE = Path(__file__).parent / "ui" / "index.html"


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    logging.basicConfig(
        level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    engine = make_engine(settings.database_url, settings.db_pool_size, settings.db_max_overflow)
    storage = LocalStorage(settings.storage_root, settings.assembly_buffer_bytes)
    ctx = AppContext(settings, engine, make_session_factory(engine), storage)

    def startup() -> None:
        storage.init()
        create_schema(engine)
        seed_tenants(ctx)
        recover_on_startup(ctx)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await run_in_threadpool(startup)
        task = asyncio.create_task(sweeper_loop(ctx))
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            engine.dispose()

    app = FastAPI(title="IMDX Track 1 - resumable transfers", version="1.0.0", lifespan=lifespan)
    app.state.ctx = ctx

    @app.exception_handler(OperationalError)
    async def _db_busy(_: Request, exc: OperationalError) -> JSONResponse:
        # 55P03 = lock_not_available (our lock_timeout while another request holds the row)
        if getattr(exc.orig, "sqlstate", None) == "55P03":
            return JSONResponse(
                {"detail": {"error": "busy", "message": "transfer is busy, retry"}},
                status_code=503,
                headers={"Retry-After": "2"},
            )
        raise exc

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> dict:
        # Deliberately unauthenticated (orchestrator probe); reveals nothing but liveness.
        with ctx.session_factory() as s:
            s.execute(text("SELECT 1"))
        return {"status": "ok"}

    if settings.enable_ui:

        @app.get("/ui", response_class=HTMLResponse, include_in_schema=False)
        def ui() -> str:
            # Static page, no data in it; the API calls it makes carry the X-API-Key.
            return _UI_FILE.read_text(encoding="utf-8")

    app.include_router(transfers.router)
    app.include_router(files.router)
    app.include_router(tenants.router)
    return app


def app_factory() -> FastAPI:  # run with: uvicorn app.main:app_factory --factory
    return create_app()

