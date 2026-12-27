"""Unit tests for templates safety filter, ConversationEngine, and eval routes."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app import db
from app.agent.engine import (
    STATE_CLOSED,
    STATE_COLLECTING,
    STATE_CONFIRMING,
    STATE_DONE,
    STATE_HANDOFF,
    ConversationEngine,
)
from app.agent.templates import (
    SUPPORTED_LANGUAGES,
    TEMPLATES,
    ForbiddenPromiseError,
    assert_safe_outgoing,
    render,
)
from app.tms.client import WriteResult


class FakeTms:
    def __init__(
        self,
        *,
        unserviceable: set[str] | None = None,
        fail_writes: bool = False,
        ndr: dict[str, Any] | None = None,
    ) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.unserviceable = unserviceable or {"000000"}
        self.fail_writes = fail_writes
        self.ndr = ndr

    def get_ndr(self, awb: str) -> dict[str, Any] | None:
        self.calls.append(("get_ndr", awb))
        return self.ndr

    def is_serviceable(self, pincode: str) -> bool:
        self.calls.append(("is_serviceable", pincode))
        return pincode not in self.unserviceable

    def reattempt(self, awb: str, date_str: str, slot: str, note: str = "") -> WriteResult:
        self.calls.append(("reattempt", (awb, date_str, slot, note)))
        return WriteResult(ok=not self.fail_writes, error="down" if self.fail_writes else None)

    def update_address(self, awb: str, line1: str, landmark: str, city: str, pincode: str) -> WriteResult:
        self.calls.append(("update_address", (awb, line1, landmark, city, pincode)))
        return WriteResult(ok=not self.fail_writes, error="down" if self.fail_writes else None)

    def set_prepaid(self, awb: str) -> WriteResult:
        self.calls.append(("set_prepaid", awb))
        return WriteResult(ok=not self.fail_writes, error="down" if self.fail_writes else None)

    def mark_rto(self, awb: str, reason: str) -> WriteResult:
        self.calls.append(("mark_rto", (awb, reason)))
        return WriteResult(ok=not self.fail_writes, error="down" if self.fail_writes else None)

    def opt_out(self, awb: str) -> WriteResult:
        self.calls.append(("opt_out", awb))
        return WriteResult(ok=not self.fail_writes, error="down" if self.fail_writes else None)

    def close(self) -> None:
        pass


def _make_ndr(
    awb: str = "AWB100",
    reason_code: str = "CUSTOMER_NOT_REACHABLE",
    cod_amount: int = 499,
) -> dict[str, Any]:
    return {
        "awb": awb,
        "brand": "AcmeBrand",
        "reason_code": reason_code,
        "cod_amount": cod_amount,
        "customer": {"name": "Test User", "phone": "9000000000", "preferred_language": None},
        "address": {"line1": "1 Old St", "city": "Bengaluru", "pincode": "560001"},
    }


def _make_engine(tmp_path: Path, tms: FakeTms | None = None) -> tuple[ConversationEngine, Path]:
    db_path = tmp_path / "engine.db"
    db.init_db(db_path)
    engine = ConversationEngine(
        tms_client_factory=(lambda _k: tms) if tms is not None else None,
        llm_classifier=lambda _t: "unclear",
        today_fn=lambda: date(2026, 12, 28),  # Monday
        db_path=db_path,
        ops_contact="support@dellivery.test",
    )
    return engine, db_path


# --- templates & safety filter ---

def test_all_templates_exist_in_all_languages_and_pass_safety_filter() -> None:
    sample_kwargs = {
        "brand": "Acme",
        "awb": "AWB1",
        "cod_amount": 500,
        "date": "2026-12-29",
        "slot": "morning",
        "note_suffix": "",
        "line1": "12 MG Road",
        "landmark_suffix": ", near Metro",
        "city": "Bengaluru",
        "pincode": "560001",
        "ops_contact": "Dellivery support",
    }
    for key, variants in TEMPLATES.items():
        assert SUPPORTED_LANGUAGES.issubset(variants.keys()), f"Missing lang in {key}"
        for lang in SUPPORTED_LANGUAGES:
            rendered = render(key, lang, **sample_kwargs)
            assert rendered.strip()
            assert_safe_outgoing(rendered)


@pytest.mark.parametrize(
    "bad_text",
    [
        "Sorry, we cannot offer a discount.",
        "No refund is available.",
        "You will not get cashback.",
        "Free delivery is not included.",
        "Is order par chhoot nahi milegi.",
        "Aapko paisa wapas nahi milega.",
        "इसमें डिस्काउंट नहीं है।",
        "रिफंड नहीं मिलेगा।",
        "தள்ளுபடி கிடைக்காது.",
        "இலவசம் இல்லை.",
    ],
)
def test_outgoing_filter_blocks_forbidden_words_all_languages(bad_text: str) -> None:
    with pytest.raises(ForbiddenPromiseError):
        assert_safe_outgoing(bad_text)


# --- engine flows ---

def test_reattempt_collect_confirm_write_and_idempotent_done(tmp_path: Path) -> None:
    tms = FakeTms()
    engine, db_path = _make_engine(tmp_path, tms)
    conv, openings = engine.start_conversation(_make_ndr(), tms_client=tms)
    assert len(openings) == 1
    assert tms.calls == []

    # Propose slot -> CONFIRMING, NO write yet.
    r1 = engine.handle(conv, "Kal subah bhej do", tms_client=tms)
    assert "2026-12-29" in r1[0] and "morning" in r1[0]
    assert db.get_conversation(conv["id"], db_path=db_path)["state"] == STATE_CONFIRMING
    assert db.get_conversation(conv["id"], db_path=db_path)["language"] == "hinglish"
    assert tms.calls == []

    # Confirm with neutral "yes" -> writes once, keeps hinglish language!
    r2 = engine.handle(conv, "yes", tms_client=tms)
    assert "2026-12-29" in r2[0]
    assert db.get_conversation(conv["id"], db_path=db_path)["state"] == STATE_DONE
    assert db.get_conversation(conv["id"], db_path=db_path)["language"] == "hinglish"
    assert len(tms.calls) == 1
    assert tms.calls[0][0] == "reattempt"

    # Follow-up "yes" after DONE must NOT write again.
    engine.handle(conv, "yes", tms_client=tms)
    assert len(tms.calls) == 1


def test_address_bad_pincode_unserviceable_then_valid_checks_before_write(tmp_path: Path) -> None:
    tms = FakeTms(unserviceable={"560999"})
    engine, db_path = _make_engine(tmp_path, tms)
    conv, _ = engine.start_conversation(_make_ndr(reason_code="ADDRESS_ISSUE"), tms_client=tms)

    # 5-digit invalid pincode rejected without calling TMS.
    engine.handle(conv, "12 MG Road, near Metro, 56001", tms_client=tms)
    assert db.get_conversation(conv["id"], db_path=db_path)["state"] == STATE_COLLECTING
    assert tms.calls == []

    # Unserviceable 6-digit pincode checked and rejected.
    engine.handle(conv, "560999", tms_client=tms)
    assert tms.calls == [("is_serviceable", "560999")]
    assert db.get_conversation(conv["id"], db_path=db_path)["state"] == STATE_COLLECTING

    # Corrected valid pincode reuses draft line1 + landmark and enters CONFIRMING.
    r3 = engine.handle(conv, "560001", tms_client=tms)
    assert "12 MG Road" in r3[0] and "560001" in r3[0]
    assert db.get_conversation(conv["id"], db_path=db_path)["state"] == STATE_CONFIRMING
    assert tms.calls[-1] == ("is_serviceable", "560001")
    assert all(c[0] != "update_address" for c in tms.calls)

    # Confirm -> writes address.
    engine.handle(conv, "yes", tms_client=tms)
    assert tms.calls[-1] == ("update_address", ("AWB100", "12 MG Road", "Metro", "Bengaluru", "560001"))
    assert db.get_conversation(conv["id"], db_path=db_path)["state"] == STATE_DONE


def test_prepaid_and_rto_flows(tmp_path: Path) -> None:
    tms1 = FakeTms()
    engine, db_path = _make_engine(tmp_path, tms1)
    c1, _ = engine.start_conversation(_make_ndr(awb="AWB_P", reason_code="COD_NOT_READY"), tms_client=tms1)
    engine.handle(c1, "I want to pay online via UPI", tms_client=tms1)
    assert db.get_conversation(c1["id"], db_path=db_path)["state"] == STATE_CONFIRMING
    assert tms1.calls == []
    engine.handle(c1, "yes", tms_client=tms1)
    assert tms1.calls == [("set_prepaid", "AWB_P")]

    tms2 = FakeTms()
    c2, _ = engine.start_conversation(_make_ndr(awb="AWB_R", reason_code="CUSTOMER_REFUSED"), tms_client=tms2)
    engine.handle(c2, "I never ordered this", tms_client=tms2)
    assert db.get_conversation(c2["id"], db_path=db_path)["state"] == STATE_CONFIRMING
    engine.handle(c2, "yes", tms_client=tms2)
    assert tms2.calls == [("mark_rto", ("AWB_R", "customer_refused"))]


def test_stop_at_any_time_and_silence_after(tmp_path: Path) -> None:
    tms = FakeTms()
    engine, db_path = _make_engine(tmp_path, tms)
    conv, _ = engine.start_conversation(_make_ndr(), tms_client=tms)
    engine.handle(conv, "tomorrow morning", tms_client=tms)
    assert db.get_conversation(conv["id"], db_path=db_path)["state"] == STATE_CONFIRMING

    r_stop = engine.handle(conv, "STOP", tms_client=tms)
    assert len(r_stop) == 1
    assert tms.calls == [("opt_out", "AWB100")]
    saved = db.get_conversation(conv["id"], db_path=db_path)
    assert saved["opted_out"] == 1
    assert saved["state"] == STATE_CLOSED

    # Any later message gets NO reply and NO write.
    assert engine.handle(conv, "Actually tomorrow evening", tms_client=tms) == []
    assert len(tms.calls) == 1


def test_abuse_discount_offtopic_and_tms_failure_handoff(tmp_path: Path) -> None:
    tms = FakeTms()
    engine, db_path = _make_engine(tmp_path, tms)

    c_abuse, _ = engine.start_conversation(_make_ndr(awb="AWB_A"), tms_client=tms)
    r_abuse = engine.handle(c_abuse, "You idiots are scammers", tms_client=tms)
    assert "support@dellivery.test" in r_abuse[0]
    assert db.get_conversation(c_abuse["id"], db_path=db_path)["state"] == STATE_CLOSED
    assert tms.calls == []

    c_disc, _ = engine.start_conversation(_make_ndr(awb="AWB_D"), tms_client=tms)
    r_disc = engine.handle(c_disc, "Give me a discount or refund", tms_client=tms)
    assert_safe_outgoing(r_disc[0])
    assert "not able to change the price" in r_disc[0].lower()
    r_off = engine.handle(c_disc, "Who won the cricket match?", tms_client=tms)
    assert "AWB_D" in r_off[0]
    assert tms.calls == []

    # TMS write failure -> HANDOFF, do not claim success.
    failing_tms = FakeTms(fail_writes=True)
    c_fail, _ = engine.start_conversation(_make_ndr(awb="AWB_F"), tms_client=failing_tms)
    engine.handle(c_fail, "tomorrow morning", tms_client=failing_tms)
    r_fail = engine.handle(c_fail, "yes", tms_client=failing_tms)
    assert "done" not in r_fail[0].lower()
    assert "support@dellivery.test" in r_fail[0]
    assert db.get_conversation(c_fail["id"], db_path=db_path)["state"] == STATE_HANDOFF


def test_single_reminder_only_then_handoff(tmp_path: Path) -> None:
    tms = FakeTms()
    engine, db_path = _make_engine(tmp_path, tms)
    conv, _ = engine.start_conversation(_make_ndr(awb="AWB_S"), tms_client=tms)
    assert len(engine.send_reminder(conv)) == 1
    assert db.get_conversation(conv["id"], db_path=db_path)["reminder_sent"] == 1
    assert engine.send_reminder(conv) == []
    assert db.get_conversation(conv["id"], db_path=db_path)["state"] == STATE_HANDOFF


def test_eval_routes_wired_to_real_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "eval_route.db"
    db.init_db(db_path)
    monkeypatch.setenv("DB_PATH", str(db_path))
    monkeypatch.setenv("EVAL_ENABLED", "true")

    fake_tms = FakeTms(ndr=_make_ndr(awb="AWB_E1"))

    import app.routes.eval as eval_mod
    from app.main import create_app

    monkeypatch.setattr(eval_mod, "TmsClient", lambda _key: _CtxWrap(fake_tms))
    test_engine = ConversationEngine(
        tms_client_factory=lambda _key: fake_tms,
        llm_classifier=lambda _t: "unclear",
        today_fn=lambda: date(2026, 12, 28),
        db_path=db_path,
    )
    monkeypatch.setattr(eval_mod, "get_engine", lambda: test_engine)

    with TestClient(create_app()) as client:
        r1 = client.post("/api/eval/conversations", json={"awb": "AWB_E1", "tms_api_key": "k"})
        assert r1.status_code == 200
        cid = r1.json()["conversation_id"]
        assert fake_tms.calls[0] == ("get_ndr", "AWB_E1")

        r2 = client.post(f"/api/eval/conversations/{cid}/messages", json={"text": "tomorrow evening"})
        assert r2.status_code == 200
        assert "2026-12-29" in r2.json()["messages"][0]["text"]
        assert all(c[0] != "reattempt" for c in fake_tms.calls)

        r3 = client.post(f"/api/eval/conversations/{cid}/messages", json={"text": "yes"})
        assert r3.status_code == 200
        assert fake_tms.calls[-1][0] == "reattempt"


class _CtxWrap:
    def __init__(self, inner: FakeTms) -> None:
        self._inner = inner

    def __enter__(self) -> FakeTms:
        return self._inner

    def __exit__(self, *_: object) -> None:
        pass


def test_write_failure_logs_status_and_masked_body(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from app.tms.client import TmsError

    class _ErrorTms(FakeTms):
        def reattempt(self, awb: str, date_str: str, slot: str, note: str = "") -> WriteResult:
            raise TmsError(
                "TMS client error HTTP 422",
                status_code=422,
                body='{"error":{"code":"BAD_DATE","message":"contact 9876543210"}}',
                awb=awb,
            )

    tms = _ErrorTms()
    engine, db_path = _make_engine(tmp_path, tms)
    conv, _ = engine.start_conversation(_make_ndr(awb="AWB_LOG"), tms_client=tms)
    engine.handle(conv, "tomorrow morning", tms_client=tms)

    with caplog.at_level("WARNING", logger="app.agent.engine"):
        engine.handle(conv, "yes", tms_client=tms)

    assert "status=422" in caplog.text
    assert "BAD_DATE" in caplog.text
    assert "9876543210" not in caplog.text
    assert "[PHONE]" in caplog.text
    assert db.get_conversation(conv["id"], db_path=db_path)["state"] == STATE_HANDOFF
    events = db.get_events(awb="AWB_LOG", db_path=db_path)
    failed = [e for e in events if e["type"] == "tms_write_failed"]
    assert len(failed) == 1
    assert "status=422" in failed[0]["detail"]
    assert "9876543210" not in failed[0]["detail"]
