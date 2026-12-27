"""FastAPI application entrypoint for Dellivery NDR Rescue."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.config import get_settings
from app.db import init_db
from app.logging_config import setup_logging
from app.routes import eval as eval_routes

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    """Initialize logging and SQLite schema before serving requests."""
    cfg = get_settings()
    setup_logging(cfg.log_level)
    init_db(cfg.db_path)
    logger.info(
        "Startup complete (eval_enabled=%s, poller_enabled=%s)",
        cfg.eval_enabled,
        cfg.poller_enabled,
    )
    yield


def create_app() -> FastAPI:
    """Build and configure the FastAPI application instance."""
    cfg = get_settings()
    app = FastAPI(title="Dellivery NDR Rescue", lifespan=lifespan)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    # Eval routes are mounted only when explicitly enabled so production stays locked down.
    if cfg.eval_enabled:
        app.include_router(eval_routes.router)

    return app


app = create_app()
