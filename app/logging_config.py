"""Central logging setup with global PII-masking filter registration."""

from __future__ import annotations

import logging
import sys
from collections.abc import Sequence

APP_LOGGER_NAME = "app"
_LOG_FORMAT = "%(asctime)s %(levelname)s [%(name)s] %(message)s"
_GLOBAL_LOGGER_NAMES = ("", "uvicorn", "uvicorn.error", "uvicorn.access")

# Kept at module scope so re-running setup_logging() never drops filters
# registered earlier (such as the PII-masking filter).
_registered_filters: list[logging.Filter] = []
_app_handler: logging.Handler | None = None


def _attach_filter_to_handler(
    handler: logging.Handler,
    log_filter: logging.Filter,
) -> None:
    if log_filter not in handler.filters:
        handler.addFilter(log_filter)


def _apply_filter_globally(log_filter: logging.Filter) -> None:
    """Attach a filter to the app handler plus root and uvicorn handlers."""
    if _app_handler is not None:
        _attach_filter_to_handler(_app_handler, log_filter)

    for name in _GLOBAL_LOGGER_NAMES:
        target_logger = logging.getLogger(name)
        for handler in target_logger.handlers:
            _attach_filter_to_handler(handler, log_filter)


def register_log_filter(log_filter: logging.Filter) -> None:
    """Register a logging.Filter (e.g. PII masker) globally across handlers.

    Filters are attached to handlers rather than only loggers because Python
    skips logger-level filters for records propagated from child loggers
    (like ``app.routes.eval`` or ``app.agent.engine``).
    """
    if log_filter not in _registered_filters:
        _registered_filters.append(log_filter)
    _apply_filter_globally(log_filter)


def setup_logging(
    level: str = "INFO",
    extra_filters: Sequence[logging.Filter] | None = None,
) -> logging.Logger:
    """Configure the ``app`` logger once and attach registered filters globally."""
    global _app_handler

    logger = logging.getLogger(APP_LOGGER_NAME)
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    logger.setLevel(numeric_level)
    # Prevent duplicate lines from bubbling up to uvicorn's root handler.
    logger.propagate = False

    if _app_handler is None:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter(_LOG_FORMAT))
        logger.addHandler(handler)
        _app_handler = handler

    for existing_filter in _registered_filters:
        _apply_filter_globally(existing_filter)

    if extra_filters:
        for log_filter in extra_filters:
            register_log_filter(log_filter)

    # Keep httpx quiet by default so outbound URLs and metadata are not spammed.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    return logger
