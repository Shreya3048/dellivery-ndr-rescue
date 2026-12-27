"""Background NDR poller and single-reminder scheduler."""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app import db
from app.agent.engine import (
    STATE_CLOSED,
    STATE_DONE,
    STATE_HANDOFF,
    ConversationEngine,
)
from app.config import get_settings
from app.tms.client import TmsClient, TmsError

logger = logging.getLogger(__name__)

DEFAULT_POLL_INTERVAL_SECONDS = 60.0
DEFAULT_MAX_NEW_PER_POLL = 50


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def poll_once(
    *,
    tms_client: Any = None,
    engine: ConversationEngine | None = None,
    db_path: str | Path | None = None,
    max_new: int = DEFAULT_MAX_NEW_PER_POLL,
) -> dict[str, int]:
    """Poll open NDRs once, creating conversations for unseen AWBs."""
    cfg = get_settings()
    if tms_client is None and not cfg.tms_api_key:
        logger.warning("Skipping NDR poll: TMS_API_KEY is not configured")
        return {"seen": 0, "created": 0, "skipped": 0}

    eng = engine or ConversationEngine(db_path=db_path)
    own_client = tms_client is None
    client = tms_client if tms_client is not None else TmsClient(cfg.tms_api_key)

    seen = 0
    created = 0
    skipped = 0
    try:
        for ndr in client.iter_ndrs(status="open", per_page=50):
            seen += 1
            awb = str(ndr.get("awb") or "").strip()
            if not awb:
                skipped += 1
                continue
            if db.get_conversation_by_awb(awb, db_path=db_path) is not None:
                skipped += 1
                continue
            eng.start_conversation(
                ndr,
                tms_client=client,
                tms_api_key=cfg.tms_api_key or None,
            )
            created += 1
            if max_new > 0 and created >= max_new:
                break
    except TmsError as exc:
        logger.warning("NDR poll failed: %s", exc)
    finally:
        if own_client and hasattr(client, "close"):
            client.close()

    logger.info("NDR poll complete seen=%d created=%d skipped=%d", seen, created, skipped)
    return {"seen": seen, "created": created, "skipped": skipped}


def _last_timestamps(
    conv: dict[str, Any],
    messages: list[dict[str, Any]],
) -> tuple[datetime | None, datetime | None]:
    """Return ``(last_customer_at, last_agent_at)`` timestamps for a conversation."""
    last_customer: datetime | None = None
    last_agent: datetime | None = None
    for msg in messages:
        ts = _parse_iso(msg.get("created_at"))
        if ts is None:
            continue
        if msg.get("sender") == "customer":
            last_customer = ts
        elif msg.get("sender") == "agent":
            last_agent = ts
    if last_agent is None:
        last_agent = _parse_iso(conv.get("created_at"))
    return last_customer, last_agent


def run_reminder_job(
    *,
    engine: ConversationEngine | None = None,
    db_path: str | Path | None = None,
    reminder_after_seconds: int | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """Send at most one reminder after timeout; hand off after a second timeout."""
    cfg = get_settings()
    threshold = (
        reminder_after_seconds
        if reminder_after_seconds is not None
        else cfg.reminder_after_seconds
    )
    current_time = now or datetime.now(timezone.utc)
    eng = engine or ConversationEngine(db_path=db_path)

    reminded = 0
    handed_off = 0
    for conv in db.list_conversations(status="open", db_path=db_path):
        if conv["opted_out"] or conv["takeover"]:
            continue
        if conv["state"] in {STATE_DONE, STATE_CLOSED, STATE_HANDOFF}:
            continue

        messages = db.get_messages(conv["id"], db_path=db_path)
        last_customer, last_agent = _last_timestamps(conv, messages)
        if last_agent is None:
            continue
        # If the customer replied after our latest outgoing message, wait for engine turn.
        if last_customer is not None and last_customer > last_agent:
            continue

        elapsed = (current_time - last_agent).total_seconds()
        if elapsed < threshold:
            continue

        if not conv["reminder_sent"]:
            sent = eng.send_reminder(conv)
            if sent:
                reminded += 1
        else:
            # Second silent timeout: send_reminder transitions to HANDOFF with no reply.
            eng.send_reminder(conv)
            handed_off += 1

    if reminded or handed_off:
        logger.info("Reminder job complete reminded=%d handed_off=%d", reminded, handed_off)
    return {"reminded": reminded, "handed_off": handed_off}


class NdrPoller:
    """Daemon thread that periodically polls open NDRs and runs reminders."""

    def __init__(
        self,
        *,
        interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
        db_path: str | Path | None = None,
    ) -> None:
        self._interval = interval_seconds
        self._db_path = db_path
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def _loop(self) -> None:
        logger.info("NDR poller started (interval=%.0fs)", self._interval)
        while not self._stop_event.is_set():
            try:
                poll_once(db_path=self._db_path)
                run_reminder_job(db_path=self._db_path)
            except Exception as exc:  # noqa: BLE001 - keep background loop alive
                logger.warning("NDR poller tick error: %s", type(exc).__name__)
            self._stop_event.wait(self._interval)
        logger.info("NDR poller stopped")

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="ndr-poller", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
