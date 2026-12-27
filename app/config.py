"""Environment-backed application configuration."""

from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv

# Load .env once on import without overriding variables already set in the environment
# (so deployment config and pytest monkeypatches always win over local defaults).
load_dotenv(override=False)

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in _TRUE_VALUES


def _parse_int(value: str | None, default: int) -> int:
    if value is None or not value.strip():
        return default
    try:
        return int(value.strip())
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    """Typed runtime settings loaded from environment variables."""

    tms_base_url: str = ""
    tms_api_key: str = ""
    gemini_api_key: str = ""
    gemini_model: str = ""
    eval_enabled: bool = False
    ops_contact: str = "Dellivery support"
    poller_enabled: bool = False
    reminder_after_seconds: int = 600
    db_path: str = "data/app.db"
    log_level: str = "INFO"


def get_settings() -> Settings:
    """Read current settings from the environment."""
    ops_contact = os.getenv("OPS_CONTACT", "").strip() or "Dellivery support"
    db_path = os.getenv("DB_PATH", "").strip() or "data/app.db"
    log_level = os.getenv("LOG_LEVEL", "").strip().upper() or "INFO"

    return Settings(
        tms_base_url=os.getenv("TMS_BASE_URL", "").strip().rstrip("/"),
        tms_api_key=os.getenv("TMS_API_KEY", "").strip(),
        gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        gemini_model=os.getenv("GEMINI_MODEL", "").strip(),
        eval_enabled=_parse_bool(os.getenv("EVAL_ENABLED"), default=False),
        ops_contact=ops_contact,
        poller_enabled=_parse_bool(os.getenv("POLLER_ENABLED"), default=False),
        reminder_after_seconds=_parse_int(
            os.getenv("REMINDER_AFTER_SECONDS"),
            default=600,
        ),
        db_path=db_path,
        log_level=log_level,
    )


settings: Settings = get_settings()
