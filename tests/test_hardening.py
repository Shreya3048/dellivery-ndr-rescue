"""Hardening tests: global PII masking, safety rules, Sunday/date bounds, minimal startup."""

from __future__ import annotations

import io
import json
import logging
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app import db
from app.agent.engine import STATE_CLOSED, STATE_DONE, ConversationEngine
from app.agent.llm import classify_with_llm
from app.agent.pii import PiiMaskingFilter
from app.agent.slots import parse_slot
from app.agent.templates import (
    SUPPORTED_LANGUAGES,
    TEMPLATES,
    assert_safe_outgoing,
    render,
)
from app.logging_config import register_log_filter, setup_logging
from app.main import create_app
from app.tms.client import WriteResult


class _FakeTms:
    def __init__(self) -> None:
        self.writes: list[tuple[str, Any]] = []

    def is_serviceable(self, pincode: str) -> bool:
        return pincode != "000000"

    def reattempt(self, awb: str, date_str: str, slot: str, note: str = "") -> WriteResult:
        self.writes.append(("reattempt", (awb, date_str, slot, note)))
        return WriteResult(ok=True)

    def set_prepaid(self, awb: str) -> WriteResult:
        self.writes.append(("set_prepaid", awb))
        return WriteResult(ok=True)

    def mark_rto(self, awb: str, reason: str) -> WriteResult:
        self.writes.append(("mark_rto", (awb, reason)))
        return WriteResult(ok=True)

    def opt_out(self, awb: str) -> WriteResult:
        self.writes.append(("opt_out", awb))
        return WriteResult(ok=True)

    def close(self) -> None:
        pass


def _ndr(awb: str = "AWB_H1", reason_code: str = "CUSTOMER_NOT_REACHABLE") -> dict[str, Any]:
    return {
        "awb": awb,
        "brand": "Acme",
        "reason_code": reason_code,
        "cod_amount": 350,
        "customer": {"name": "Ravi Kumar", "phone": "9876543210", "preferred_language": None},
        "address": {"line1": "Flat 4B MG Road", "city": "Bengaluru", "pincode": "560001"},
    }


def test_global_pii_filter_masks_app_and_root_logs() -> None:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    root_logger = logging.getLogger()
    root_logger.addHandler(handler)
    try:
        register_log_filter(PiiMaskingFilter())
        setup_logging("INFO")

        root_logger.warning(
            "Leak check phone=%s email=%s addr=%s",
            "+91 98765 43210",
            "secret@example.com",
            "Full address: 12 Park Street, Kolkata 700016",
        )
        logging.getLogger("app.test_hardening").info(
            "Child log 9123456789 Flat 9C, Indiranagar, 560038"
        )
    finally:
        root_logger.removeHandler(handler)

    output = stream.getvalue()
    assert "98765" not in output
    assert "43210" not in output
    assert "secret@example.com" not in output
    assert "12 Park Street" not in output
    assert "[PHONE]" in output
    assert "[EMAIL]" in output
    assert "[ADDRESS]" in output


def test_phone_and_address_never_sent_to_llm_or_logs(tmp_path: Path) -> None:
    db_path = tmp_path / "pii_llm.db"
    db.init_db(db_path)
    sent_payloads: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sent_payloads.append(body["contents"][0]["parts"][0]["text"])
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": '{"intent":"unclear"}'}]}}]},
        )

    raw_msg = "Reach me at 9876543210, Flat 4B, MG Road, Bengaluru 560001 please"
    stream = io.StringIO()
    cap_handler = logging.StreamHandler(stream)
    app_logger = logging.getLogger("app")
    app_logger.addHandler(cap_handler)
    try:
        register_log_filter(PiiMaskingFilter())
        setup_logging("INFO")
        intent = classify_with_llm(
            raw_msg,
            api_key="dummy-key",
            model="gemini-test",
            transport=httpx.MockTransport(handler),
        )
        assert intent == "unclear"

        tms = _FakeTms()
        engine = ConversationEngine(
            tms_client_factory=lambda _k: tms,
            llm_classifier=lambda text: classify_with_llm(
                text,
                api_key="dummy-key",
                model="gemini-test",
                transport=httpx.MockTransport(handler),
            ),
            today_fn=lambda: date(2026, 12, 28),
            db_path=db_path,
        )
        conv, _ = engine.start_conversation(_ndr(), tms_client=tms)
        engine.handle(conv, raw_msg, tms_client=tms)
    finally:
        app_logger.removeHandler(cap_handler)

    for sent in sent_payloads:
        assert "9876543210" not in sent
        assert "Flat 4B" not in sent
        assert "MG Road" not in sent
        assert "[PHONE]" in sent
        assert "[ADDRESS]" in sent

    logs = stream.getvalue()
    assert "9876543210" not in logs
    assert "Flat 4B" not in logs
    assert "MG Road" not in logs


def test_stop_never_gets_second_message_even_with_reminders(tmp_path: Path) -> None:
    db_path = tmp_path / "stop.db"
    db.init_db(db_path)
    tms = _FakeTms()
    engine = ConversationEngine(
        tms_client_factory=lambda _k: tms,
        llm_classifier=lambda _t: "unclear",
        today_fn=lambda: date(2026, 12, 28),
        db_path=db_path,
    )
    conv, _ = engine.start_conversation(_ndr(), tms_client=tms)

    first = engine.handle(conv, "STOP", tms_client=tms)
    assert len(first) == 1
    assert tms.writes == [("opt_out", "AWB_H1")]
    assert db.get_conversation(conv["id"], db_path=db_path)["state"] == STATE_CLOSED

    # Repeated messages and reminder attempts must ALL stay silent.
    assert engine.handle(conv, "STOP", tms_client=tms) == []
    assert engine.handle(conv, "Hello, deliver tomorrow morning", tms_client=tms) == []
    assert engine.send_reminder(conv) == []
    assert len(tms.writes) == 1


def test_all_templates_have_zero_forbidden_words() -> None:
    kwargs = {
        "brand": "Acme",
        "awb": "AWB1",
        "cod_amount": 350,
        "date": "2026-12-29",
        "slot": "morning",
        "note_suffix": "",
        "line1": "12 MG Road",
        "landmark_suffix": ", near Metro",
        "city": "Bengaluru",
        "pincode": "560001",
        "ops_contact": "Dellivery support",
    }
    for key in TEMPLATES:
        for lang in SUPPORTED_LANGUAGES:
            assert_safe_outgoing(render(key, lang, **kwargs))


def test_sunday_and_date_range_rules_exhaustive() -> None:
    # Start on every day of the week (Mon 2026-12-28 .. Sun 2027-01-03).
    base_monday = date(2026, 12, 28)
    for start_offset in range(7):
        today = base_monday + timedelta(days=start_offset)
        max_allowed = today + timedelta(days=3)
        for req_offset in range(-2, 10):
            requested = today + timedelta(days=req_offset)
            res = parse_slot(f"{requested.isoformat()} morning", today)
            assert res.date is not None
            assert today <= res.date <= max_allowed
            assert res.date.weekday() != 6  # Never Sunday!
            if today <= requested <= max_allowed and requested.weekday() == 6:
                assert res.moved_from_sunday is True
                assert res.note is not None


def test_idempotent_done_never_repeats_write(tmp_path: Path) -> None:
    db_path = tmp_path / "idem.db"
    db.init_db(db_path)
    tms = _FakeTms()
    engine = ConversationEngine(
        tms_client_factory=lambda _k: tms,
        llm_classifier=lambda _t: "unclear",
        today_fn=lambda: date(2026, 12, 28),
        db_path=db_path,
    )
    conv, _ = engine.start_conversation(_ndr(), tms_client=tms)
    engine.handle(conv, "tomorrow morning", tms_client=tms)
    engine.handle(conv, "yes", tms_client=tms)
    assert db.get_conversation(conv["id"], db_path=db_path)["state"] == STATE_DONE
    assert len(tms.writes) == 1

    # Multiple follow-up intents must never cause a second write.
    for follow_up in ("yes", "tomorrow evening", "prepaid", "return it"):
        engine.handle(conv, follow_up, tms_client=tms)
    assert len(tms.writes) == 1


def test_starts_cleanly_without_llm_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "minimal.db"
    monkeypatch.setenv("TMS_BASE_URL", "https://tms.example")
    monkeypatch.setenv("TMS_API_KEY", "test-only-key")
    monkeypatch.setenv("EVAL_ENABLED", "true")
    monkeypatch.setenv("DB_PATH", str(db_path))
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    monkeypatch.delenv("POLLER_ENABLED", raising=False)
    monkeypatch.delenv("OPS_CONTACT", raising=False)
    monkeypatch.delenv("REMINDER_AFTER_SECONDS", raising=False)

    assert classify_with_llm("ambiguous text") == "unclear"

    with TestClient(create_app()) as client:
        assert client.get("/health").json() == {"status": "ok"}
        # Eval route is registered (404 for unknown conversation, not route-missing).
        r = client.post("/api/eval/conversations/does-not-exist/messages", json={"text": "hi"})
        assert r.status_code == 404
        assert r.json()["detail"] == "Conversation not found"


def test_pii_filter_preserves_uvicorn_access_formatter_args() -> None:
    from uvicorn.logging import AccessFormatter

    filt = PiiMaskingFilter()
    formatter = AccessFormatter(
        '%(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s',
        use_colors=False,
    )
    record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='%s - "%s %s HTTP/%s" %d',
        args=(
            "127.0.0.1:54321",
            "GET",
            "/api/console/conversations?phone=9876543210&email=user@example.com",
            "1.1",
            200,
        ),
        exc_info=None,
    )

    assert filt.filter(record) is True
    assert isinstance(record.args, tuple) and len(record.args) == 5

    formatted = formatter.format(record)
    assert "9876543210" not in formatted
    assert "user@example.com" not in formatted
    assert "[PHONE]" in formatted
    assert "[EMAIL]" in formatted
    assert "127.0.0.1:54321" in formatted
    assert "GET" in formatted
    assert "200" in formatted


def test_pii_filter_preserves_dict_args() -> None:
    filt = PiiMaskingFilter()
    record = logging.LogRecord(
        name="app.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="phone=%(phone)s email=%(email)s count=%(count)d",
        args={"phone": "9876543210", "email": "a@b.co", "count": 3},
        exc_info=None,
    )

    assert filt.filter(record) is True
    assert isinstance(record.args, dict)
    assert record.args["count"] == 3
    rendered = record.getMessage()
    assert "9876543210" not in rendered
    assert "a@b.co" not in rendered
    assert "[PHONE]" in rendered
    assert "[EMAIL]" in rendered
    assert "count=3" in rendered
