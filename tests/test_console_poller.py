"""Tests for the background NDR poller, reminder job, console API, and UI routes."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app import db
from app.agent.engine import STATE_DONE, STATE_HANDOFF, ConversationEngine
from app.main import create_app
from app.poller import poll_once, run_reminder_job
from app.routes import console as console_routes
from app.tms.client import WriteResult


class _FakeTms:
    def __init__(self, ndrs: list[dict[str, Any]] | None = None) -> None:
        self._ndrs = ndrs or []
        self.writes: list[tuple[str, Any]] = []

    def iter_ndrs(self, status: str = "open", per_page: int = 50):
        _ = (status, per_page)
        yield from self._ndrs

    def get_ndr(self, awb: str) -> dict[str, Any] | None:
        return next((n for n in self._ndrs if n["awb"] == awb), None)

    def reattempt(self, awb: str, date_str: str, slot: str, note: str = "") -> WriteResult:
        self.writes.append(("reattempt", (awb, date_str, slot, note)))
        return WriteResult(ok=True)

    def close(self) -> None:
        pass


def _ndr(awb: str, brand: str = "Acme", reason_code: str = "CUSTOMER_NOT_REACHABLE") -> dict[str, Any]:
    return {
        "awb": awb,
        "brand": brand,
        "reason_code": reason_code,
        "cod_amount": 400,
        "customer": {"name": "Alice", "phone": "9000000000", "preferred_language": None},
        "address": {"line1": "10 Main St", "city": "Bengaluru", "pincode": "560001"},
    }


def test_poll_once_skips_existing_awb(tmp_path: Path) -> None:
    db_path = tmp_path / "poll.db"
    db.init_db(db_path)
    tms = _FakeTms([_ndr("AWB1"), _ndr("AWB2")])
    engine = ConversationEngine(
        tms_client_factory=lambda _k: tms,
        llm_classifier=lambda _t: "unclear",
        today_fn=lambda: date(2026, 12, 28),
        db_path=db_path,
    )

    first = poll_once(tms_client=tms, engine=engine, db_path=db_path)
    assert first == {"seen": 2, "created": 2, "skipped": 0}

    second = poll_once(tms_client=tms, engine=engine, db_path=db_path)
    assert second == {"seen": 2, "created": 0, "skipped": 2}


def test_reminder_job_sends_once_then_hands_off(tmp_path: Path) -> None:
    db_path = tmp_path / "rem.db"
    db.init_db(db_path)
    tms = _FakeTms([_ndr("AWB_R1")])
    engine = ConversationEngine(
        tms_client_factory=lambda _k: tms,
        llm_classifier=lambda _t: "unclear",
        today_fn=lambda: date(2026, 12, 28),
        db_path=db_path,
    )
    conv, _ = engine.start_conversation(_ndr("AWB_R1"), tms_client=tms)
    t0 = datetime.fromisoformat(conv["created_at"])

    # Before timeout -> nothing sent.
    assert run_reminder_job(
        engine=engine,
        db_path=db_path,
        reminder_after_seconds=600,
        now=t0 + timedelta(seconds=300),
    ) == {"reminded": 0, "handed_off": 0}

    # First timeout -> exactly ONE reminder sent.
    assert run_reminder_job(
        engine=engine,
        db_path=db_path,
        reminder_after_seconds=600,
        now=t0 + timedelta(seconds=601),
    ) == {"reminded": 1, "handed_off": 0}
    assert len(db.get_messages(conv["id"], db_path=db_path)) == 2

    # Second timeout -> HANDOFF, no second reminder sent.
    assert run_reminder_job(
        engine=engine,
        db_path=db_path,
        reminder_after_seconds=600,
        now=t0 + timedelta(seconds=1300),
    ) == {"reminded": 0, "handed_off": 1}
    final = db.get_conversation(conv["id"], db_path=db_path)
    assert final["state"] == STATE_HANDOFF
    assert final["outcome"] == "no_reply"
    assert len(db.get_messages(conv["id"], db_path=db_path)) == 2


def test_console_api_takeover_metrics_and_pages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "console.db"
    db.init_db(db_path)
    monkeypatch.setenv("DB_PATH", str(db_path))
    monkeypatch.setenv("EVAL_ENABLED", "false")
    monkeypatch.setenv("POLLER_ENABLED", "false")

    fake_tms = _FakeTms([_ndr("AWB_C1", brand="BrandX"), _ndr("AWB_C2", brand="BrandY")])
    test_engine = ConversationEngine(
        tms_client_factory=lambda _k: fake_tms,
        llm_classifier=lambda _t: "unclear",
        today_fn=lambda: date(2026, 12, 28),
        db_path=db_path,
    )
    monkeypatch.setattr(console_routes, "get_engine", lambda: test_engine)

    c1, _ = test_engine.start_conversation(_ndr("AWB_C1", brand="BrandX"), tms_client=fake_tms, tms_api_key="secret")
    c2, _ = test_engine.start_conversation(_ndr("AWB_C2", brand="BrandY", reason_code="ADDRESS_ISSUE"), tms_client=fake_tms, tms_api_key="secret")

    # Resolve c1 (reattempt) and record one LLM classification event.
    test_engine.handle(c1, "tomorrow morning", tms_client=fake_tms)
    test_engine.handle(c1, "yes", tms_client=fake_tms)
    db.add_event("AWB_C1", "intent_classified", "intent=unclear source=llm", conversation_id=c1["id"], db_path=db_path)

    with TestClient(create_app()) as client:
        # Root redirects to /console; static pages load.
        root_resp = client.get("/", follow_redirects=False)
        assert root_resp.status_code == 302
        assert root_resp.headers["location"] == "/console"
        assert client.get("/console").status_code == 200
        assert client.get("/chat").status_code == 200

        # Filters + no tms_api_key leakage.
        rows = client.get("/api/console/conversations", params={"brand": "BrandX"}).json()
        assert len(rows) == 1 and rows[0]["awb"] == "AWB_C1"
        assert "tms_api_key" not in rows[0]

        detail = client.get(f"/api/console/conversations/{c1['id']}").json()
        assert "tms_api_key" not in detail["conversation"]
        assert detail["conversation"]["state"] == STATE_DONE
        assert len(detail["messages"]) >= 3
        assert len(detail["timeline"]) >= 3

        # Takeover suppresses auto-replies.
        assert client.post(f"/api/console/conversations/{c2['id']}/takeover").status_code == 200
        chat_resp = client.post(
            f"/api/console/chat/conversations/{c2['id']}/messages",
            json={"text": "tomorrow morning"},
        ).json()
        assert chat_resp["replies"] == []

        # Human message works, forbidden word blocked.
        bad = client.post(
            f"/api/console/conversations/{c2['id']}/human-message",
            json={"text": "We can give you a discount"},
        )
        assert bad.status_code == 400
        good = client.post(
            f"/api/console/conversations/{c2['id']}/human-message",
            json={"text": "Hi, this is ops checking your address."},
        )
        assert good.status_code == 200
        assert good.json()["message"]["sender"] == "human"

        # Release resumes auto-reply.
        assert client.post(f"/api/console/conversations/{c2['id']}/release").status_code == 200
        resumed = client.post(
            f"/api/console/chat/conversations/{c2['id']}/messages",
            json={"text": "tomorrow morning"},
        ).json()
        assert len(resumed["replies"]) == 1

        # Opted-out blocks human messages too.
        db.update_conversation(c2["id"], opted_out=1, db_path=db_path)
        assert client.post(
            f"/api/console/conversations/{c2['id']}/human-message",
            json={"text": "Hello"},
        ).status_code == 409

        # Metrics.
        m = client.get("/api/console/metrics").json()
        assert m["contacted"] == 2
        assert m["resolved"] == 1
        assert m["rescued"] == 1
        assert m["rescued_pct"] == 50.0
        assert m["llm_calls"] == 1
        assert m["cost_per_rescued_usd"] is not None
        assert m["median_time_to_resolve_seconds"] is not None

        # Timeline endpoint.
        tl = client.get("/api/console/shipments/AWB_C1/timeline").json()
        assert tl["awb"] == "AWB_C1"
        assert len(tl["timeline"]) >= 3
