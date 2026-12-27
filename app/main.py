"""FastAPI application entrypoint for Dellivery NDR Rescue."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.agent.pii import PiiMaskingFilter
from app.config import get_settings
from app.db import init_db
from app.logging_config import register_log_filter, setup_logging
from app.poller import NdrPoller
from app.routes import console as console_routes
from app.routes import eval as eval_routes

logger = logging.getLogger(__name__)
CONSOLE_DIR = Path(__file__).resolve().parent / "console"


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    """Initialize PII-masked logging, SQLite schema, and optional background poller."""
    cfg = get_settings()
    register_log_filter(PiiMaskingFilter())
    setup_logging(cfg.log_level)
    init_db(cfg.db_path)

    poller: NdrPoller | None = None
    if cfg.poller_enabled:
        poller = NdrPoller(db_path=cfg.db_path)
        poller.start()

    logger.info(
        "Startup complete (eval_enabled=%s, poller_enabled=%s)",
        cfg.eval_enabled,
        cfg.poller_enabled,
    )
    try:
        yield
    finally:
        if poller is not None:
            poller.stop()


def create_app() -> FastAPI:
    """Build and configure the FastAPI application instance."""
    cfg = get_settings()
    app = FastAPI(title="Dellivery NDR Rescue", lifespan=lifespan)

    @app.get("/")
    def root() -> RedirectResponse:
        return RedirectResponse(url="/console", status_code=302)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/console")
    def console_page() -> FileResponse:
        return FileResponse(CONSOLE_DIR / "index.html")

    @app.get("/chat")
    def chat_page() -> FileResponse:
        return FileResponse(CONSOLE_DIR / "chat.html")

    app.include_router(console_routes.router)
    app.mount("/static", StaticFiles(directory=str(CONSOLE_DIR)), name="static")

    # Eval routes are mounted only when explicitly enabled so production stays locked down.
    if cfg.eval_enabled:
        app.include_router(eval_routes.router)

    return app


app = create_app()
