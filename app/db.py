"""SQLite persistence layer for conversations, messages, and shipment events."""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.config import get_settings

# SQLite allows only one writer at a time; a process-wide lock prevents
# transient "database is locked" errors when FastAPI handles concurrent requests.
_DB_LOCK = threading.Lock()

VALID_SENDERS = frozenset({"customer", "agent", "human"})

_UPDATABLE_CONVERSATION_FIELDS = frozenset(
    {
        "awb",
        "brand",
        "reason_code",
        "language",
        "state",
        "status",
        "customer_name",
        "tms_api_key",
        "resolved_at",
        "outcome",
        "takeover",
        "reminder_sent",
        "opted_out",
    }
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    awb TEXT NOT NULL,
    brand TEXT,
    reason_code TEXT,
    language TEXT,
    state TEXT NOT NULL DEFAULT 'greeting',
    status TEXT NOT NULL DEFAULT 'open',
    customer_name TEXT,
    tms_api_key TEXT,
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    outcome TEXT,
    takeover INTEGER NOT NULL DEFAULT 0,
    reminder_sent INTEGER NOT NULL DEFAULT 0,
    opted_out INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL,
    sender TEXT NOT NULL CHECK (sender IN ('customer', 'agent', 'human')),
    text TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (conversation_id) REFERENCES conversations (id)
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    awb TEXT NOT NULL,
    conversation_id TEXT,
    type TEXT NOT NULL,
    detail TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS conversation_context (
    conversation_id TEXT PRIMARY KEY,
    data_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (conversation_id) REFERENCES conversations (id)
);

CREATE INDEX IF NOT EXISTS idx_conversations_awb ON conversations (awb);
CREATE INDEX IF NOT EXISTS idx_messages_conversation_id ON messages (conversation_id);
CREATE INDEX IF NOT EXISTS idx_events_awb ON events (awb);
CREATE INDEX IF NOT EXISTS idx_events_conversation_id ON events (conversation_id);
"""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _resolve_db_path(db_path: str | Path | None) -> Path:
    raw = db_path if db_path is not None else get_settings().db_path
    return Path(raw)


def _connect(db_path: str | Path | None = None) -> sqlite3.Connection:
    path = _resolve_db_path(db_path)
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    # One connection per call avoids sharing sqlite3 connection state across threads.
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(db_path: str | Path | None = None) -> None:
    """Create database tables and indexes if they do not already exist."""
    with _DB_LOCK, closing(_connect(db_path)) as conn, conn:
        conn.executescript(_SCHEMA_SQL)


def create_conversation(
    *,
    awb: str,
    conversation_id: str | None = None,
    brand: str | None = None,
    reason_code: str | None = None,
    language: str | None = None,
    state: str = "greeting",
    status: str = "open",
    customer_name: str | None = None,
    tms_api_key: str | None = None,
    outcome: str | None = None,
    takeover: int = 0,
    reminder_sent: int = 0,
    opted_out: int = 0,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Insert a new conversation row and return it as a dict."""
    conv_id = conversation_id or uuid.uuid4().hex
    created_at = _utc_now()
    with _DB_LOCK, closing(_connect(db_path)) as conn, conn:
        conn.execute(
            """
            INSERT INTO conversations (
                id, awb, brand, reason_code, language, state, status,
                customer_name, tms_api_key, created_at, resolved_at,
                outcome, takeover, reminder_sent, opted_out
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)
            """,
            (
                conv_id,
                awb,
                brand,
                reason_code,
                language,
                state,
                status,
                customer_name,
                tms_api_key,
                created_at,
                outcome,
                int(takeover),
                int(reminder_sent),
                int(opted_out),
            ),
        )
        row = conn.execute(
            "SELECT * FROM conversations WHERE id = ?",
            (conv_id,),
        ).fetchone()
    return dict(row)


def get_conversation(
    conversation_id: str,
    *,
    db_path: str | Path | None = None,
) -> dict[str, Any] | None:
    """Return a single conversation by ID, or None if not found."""
    with _DB_LOCK, closing(_connect(db_path)) as conn:
        row = conn.execute(
            "SELECT * FROM conversations WHERE id = ?",
            (conversation_id,),
        ).fetchone()
    return dict(row) if row is not None else None


def get_conversation_by_awb(
    awb: str,
    *,
    db_path: str | Path | None = None,
) -> dict[str, Any] | None:
    """Return the most recent conversation for an AWB, or None if absent."""
    with _DB_LOCK, closing(_connect(db_path)) as conn:
        row = conn.execute(
            """
            SELECT * FROM conversations
            WHERE awb = ?
            ORDER BY created_at DESC, rowid DESC
            LIMIT 1
            """,
            (awb,),
        ).fetchone()
    return dict(row) if row is not None else None


def list_conversations(
    *,
    status: str | None = None,
    db_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """List conversations, optionally filtered by status, newest first."""
    with _DB_LOCK, closing(_connect(db_path)) as conn:
        if status is not None:
            rows = conn.execute(
                """
                SELECT * FROM conversations
                WHERE status = ?
                ORDER BY created_at DESC, rowid DESC
                """,
                (status,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM conversations ORDER BY created_at DESC, rowid DESC"
            ).fetchall()
    return [dict(row) for row in rows]


def update_conversation(
    conversation_id: str,
    *,
    db_path: str | Path | None = None,
    **fields: Any,
) -> dict[str, Any] | None:
    """Update allowed columns on a conversation and return the updated row."""
    if not fields:
        return get_conversation(conversation_id, db_path=db_path)

    # Allowlist column names so dynamic SQL can never interpolate untrusted keys.
    invalid_keys = set(fields) - _UPDATABLE_CONVERSATION_FIELDS
    if invalid_keys:
        joined = ", ".join(sorted(invalid_keys))
        raise ValueError(f"Unsupported conversation fields: {joined}")

    assignments = ", ".join(f"{key} = ?" for key in fields)
    values = [*fields.values(), conversation_id]

    with _DB_LOCK, closing(_connect(db_path)) as conn, conn:
        conn.execute(
            f"UPDATE conversations SET {assignments} WHERE id = ?",
            values,
        )
        row = conn.execute(
            "SELECT * FROM conversations WHERE id = ?",
            (conversation_id,),
        ).fetchone()
    return dict(row) if row is not None else None


def add_message(
    conversation_id: str,
    sender: str,
    text: str,
    *,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Persist one message for a conversation and return the created row."""
    if sender not in VALID_SENDERS:
        raise ValueError(f"Invalid sender '{sender}'; expected one of {sorted(VALID_SENDERS)}")

    created_at = _utc_now()
    with _DB_LOCK, closing(_connect(db_path)) as conn, conn:
        cursor = conn.execute(
            """
            INSERT INTO messages (conversation_id, sender, text, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (conversation_id, sender, text, created_at),
        )
        row = conn.execute(
            "SELECT * FROM messages WHERE id = ?",
            (cursor.lastrowid,),
        ).fetchone()
    return dict(row)


def get_messages(
    conversation_id: str,
    *,
    db_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Return all messages for a conversation in chronological order."""
    with _DB_LOCK, closing(_connect(db_path)) as conn:
        rows = conn.execute(
            """
            SELECT * FROM messages
            WHERE conversation_id = ?
            ORDER BY id ASC
            """,
            (conversation_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def add_event(
    awb: str,
    event_type: str,
    detail: str | None = None,
    *,
    conversation_id: str | None = None,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Append an entry to the per-shipment event timeline."""
    created_at = _utc_now()
    with _DB_LOCK, closing(_connect(db_path)) as conn, conn:
        cursor = conn.execute(
            """
            INSERT INTO events (awb, conversation_id, type, detail, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (awb, conversation_id, event_type, detail, created_at),
        )
        row = conn.execute(
            "SELECT * FROM events WHERE id = ?",
            (cursor.lastrowid,),
        ).fetchone()
    return dict(row)


def get_events(
    *,
    awb: str | None = None,
    conversation_id: str | None = None,
    db_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Return timeline events filtered by AWB and/or conversation ID."""
    clauses: list[str] = []
    params: list[Any] = []
    if awb is not None:
        clauses.append("awb = ?")
        params.append(awb)
    if conversation_id is not None:
        clauses.append("conversation_id = ?")
        params.append(conversation_id)

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with _DB_LOCK, closing(_connect(db_path)) as conn:
        rows = conn.execute(
            f"SELECT * FROM events {where_sql} ORDER BY id ASC",
            params,
        ).fetchall()
    return [dict(row) for row in rows]


def get_context(
    conversation_id: str,
    *,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Return persisted JSON context for a conversation (or an empty dict)."""
    with _DB_LOCK, closing(_connect(db_path)) as conn:
        row = conn.execute(
            "SELECT data_json FROM conversation_context WHERE conversation_id = ?",
            (conversation_id,),
        ).fetchone()
    if row is None:
        return {}
    data = json.loads(row["data_json"])
    return data if isinstance(data, dict) else {}


def set_context(
    conversation_id: str,
    data: dict[str, Any],
    *,
    db_path: str | Path | None = None,
) -> None:
    """Persist JSON context for a conversation across requests and restarts."""
    now = _utc_now()
    encoded = json.dumps(data, ensure_ascii=False)
    with _DB_LOCK, closing(_connect(db_path)) as conn, conn:
        conn.execute(
            """
            INSERT INTO conversation_context (conversation_id, data_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(conversation_id) DO UPDATE SET
                data_json = excluded.data_json,
                updated_at = excluded.updated_at
            """,
            (conversation_id, encoded, now),
        )
