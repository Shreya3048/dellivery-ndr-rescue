"""Unit tests for language, PII masking, intents, slots, address, and LLM fallback."""

from __future__ import annotations

import json
import logging
from datetime import date

import httpx
import pytest

from app.agent.address import parse_address
from app.agent.intents import classify
from app.agent.language import detect_language
from app.agent.llm import classify_with_llm
from app.agent.pii import PiiMaskingFilter, mask_pii
from app.agent.slots import parse_slot


# --- language.py ---

@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Please deliver tomorrow morning", "en"),
        ("Deliver to me at home", "en"),
        ("Please pass it to security", "en"),
        ("Kal subah ghar par bhej dena", "hinglish"),
        ("Nahi chahiye, wapas bhej do", "hinglish"),
        ("कल सुबह डिलीवर कर दीजिए", "hi"),
        ("मुझे नहीं चाहिए", "hi"),
        ("நாளை காலை அனுப்புங்கள்", "ta"),
        ("எனக்கு வேண்டாம்", "ta"),
        ("", "en"),
    ],
)
def test_detect_language(text: str, expected: str) -> None:
    assert detect_language(text) == expected


# --- pii.py ---

def test_mask_pii_phone_email_address() -> None:
    raw = "Call me on +91 98765 43210 or 9123456789, email user.test@example.com, Flat 4B, MG Road, 560001"
    masked = mask_pii(raw)
    assert "98765" not in masked
    assert "9123456789" not in masked
    assert "user.test@example.com" not in masked
    assert "Flat 4B" not in masked
    assert "[PHONE]" in masked
    assert "[EMAIL]" in masked
    assert "[ADDRESS]" in masked


def test_mask_pii_leaves_plain_text_and_6digit_pincode() -> None:
    assert mask_pii("Tomorrow morning please") == "Tomorrow morning please"
    assert mask_pii("Pincode 560001") == "Pincode 560001"


def test_pii_masking_log_filter_masks_args() -> None:
    filt = PiiMaskingFilter()
    record = logging.LogRecord(
        name="app.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Customer %s email %s addr %s",
        args=("9876543210", "a@b.co", "Full address: 12 MG Road, Bengaluru 560001"),
        exc_info=None,
    )
    assert filt.filter(record) is True
    rendered = record.getMessage()
    assert "9876543210" not in rendered
    assert "a@b.co" not in rendered
    assert "12 MG Road" not in rendered
    assert "[PHONE]" in rendered
    assert "[EMAIL]" in rendered
    assert "[ADDRESS]" in rendered


# --- intents.py ---

@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("STOP", "stop"),
        ("please stop messaging me", "stop"),
        ("message mat karo, band karo", "stop"),
        ("मैसेज मत भेजो", "stop"),
        ("மெசேஜ் அனுப்பாதீர்கள்", "stop"),
        ("stoppage", "unclear"),  # whole-word check on STOP
        ("You idiots are useless scammers", "abuse"),
        ("bakwas service hai", "abuse"),
        ("बहुत बकवास सर्विस", "abuse"),
        ("நீங்கள் முட்டாள்", "abuse"),
        ("Can you give me a discount?", "asks_discount"),
        ("thoda price kam karo", "asks_discount"),
        ("डिस्काउंट मिलेगा क्या?", "asks_discount"),
        ("தள்ளுபடி கிடைக்குமா?", "asks_discount"),
        ("I never ordered this, return it", "refuse_rto"),
        ("nahi chahiye wapas bhej do", "refuse_rto"),
        ("मैंने ऑर्डर नहीं किया", "refuse_rto"),
        ("நான் ஆர்டர் செய்யவில்லை வேண்டாம்", "refuse_rto"),
        ("Send me UPI link, I will pay online", "wants_prepaid"),
        ("cash nahi hai prepaid kar do", "wants_prepaid"),
        ("प्रीपेड करना है", "wants_prepaid"),
        ("ஆன்லைன் பேமென்ட் லிங்க் அனுப்புங்கள்", "wants_prepaid"),
        ("Address is wrong: 12 MG Road, near Metro, 560001", "provides_address"),
        ("Delivery tomorrow morning", "provides_slot"),
        ("Kal subah bhejna", "provides_slot"),
        ("कल सुबह", "provides_slot"),
        ("நாளை காலை", "provides_slot"),
        ("Who won the cricket match?", "offtopic"),
        ("Yes, go ahead", "yes"),
        ("haan theek hai", "yes"),
        ("हाँ बिल्कुल", "yes"),
        ("ஆம் சரி", "yes"),
        ("No, wait", "no"),
        ("nahi galat", "no"),
        ("नहीं गलत", "no"),
        ("இல்லை தவறு", "no"),
        ("hmm maybe later idk", "unclear"),
    ],
)
def test_classify_intents(text: str, expected: str) -> None:
    assert classify(text, today_ist=date(2026, 12, 28)) == expected


@pytest.mark.parametrize(
    "text",
    [
        "ha",
        "haa",
        "haan",
        "han",
        "haa kr do",
        "ji",
        "ji haan",
        "theek hai",
        "thik hai",
        "ok",
        "okay",
        "sahi hai",
        "kar do",
        "kr do",
        "kardo",
        "done",
        "confirm",
        "आगे बढ़ो",
        "हां कर दो",
        "ठीक है",
        "சரி",
        "ஆம்",
        "ok pannunga",
    ],
)
def test_yes_phrases_all_languages(text: str) -> None:
    assert classify(text, today_ist=date(2026, 12, 28)) == "yes"


@pytest.mark.parametrize(
    "text",
    [
        "kal subah bhej do",
        "parso shaam kar do",
        "aaj dopahar kr do",
        "ok tomorrow morning",
        "haan kal subah",
    ],
)
def test_slot_requests_not_treated_as_yes(text: str) -> None:
    assert classify(text, today_ist=date(2026, 12, 28)) == "provides_slot"


# --- slots.py ---

def test_parse_slot_multilingual_and_unpack() -> None:
    monday = date(2026, 12, 28)  # Monday

    d, s = parse_slot("today morning", monday)
    assert (d, s) == (date(2026, 12, 28), "morning")

    d, s = parse_slot("tomorrow afternoon", monday)
    assert (d, s) == (date(2026, 12, 29), "afternoon")

    d, s = parse_slot("parso shaam", monday)
    assert (d, s) == (date(2026, 12, 30), "evening")

    d, s = parse_slot("आज सुबह", monday)
    assert (d, s) == (date(2026, 12, 28), "morning")

    d, s = parse_slot("कल दोपहर", monday)
    assert (d, s) == (date(2026, 12, 29), "afternoon")

    d, s = parse_slot("परसों शाम", monday)
    assert (d, s) == (date(2026, 12, 30), "evening")

    d, s = parse_slot("இன்று காலை", monday)
    assert (d, s) == (date(2026, 12, 28), "morning")

    d, s = parse_slot("நாளை மதியம்", monday)
    assert (d, s) == (date(2026, 12, 29), "afternoon")

    d, s = parse_slot("நாளை மறுநாள் மாலை", monday)
    assert (d, s) == (date(2026, 12, 30), "evening")


def test_parse_slot_moves_sunday_and_clamps_window() -> None:
    saturday = date(2026, 12, 26)  # Saturday; tomorrow is Sunday 2026-12-27
    res = parse_slot("tomorrow morning", saturday)
    assert res.date == date(2026, 12, 28)  # Monday
    assert res.slot == "morning"
    assert res.moved_from_sunday is True
    assert res.note and "Sunday" in res.note

    # Thursday + 3 days = Sunday -> Monday would exceed +3, so shift to Saturday inside window.
    thursday = date(2026, 12, 24)
    res2 = parse_slot("in 5 days evening", thursday)
    assert res2.clamped is True
    assert res2.moved_from_sunday is True
    assert res2.date == date(2026, 12, 26)
    assert res2.date.weekday() != 6


# --- address.py ---

def test_parse_address_variants() -> None:
    a1 = parse_address("Address is wrong. Full address: 12 MG Road, near Metro Station, 560001")
    assert a1 == {
        "line1": "12 MG Road",
        "landmark": "Metro Station",
        "pincode": "560001",
        "pincode_invalid": False,
    }

    a2 = parse_address("Flat 4B Nehru Nagar, Temple ke paas, 400013")
    assert a2 == {
        "line1": "Flat 4B Nehru Nagar",
        "landmark": "Temple",
        "pincode": "400013",
        "pincode_invalid": False,
    }

    a3 = parse_address("मकान 14, शिव मंदिर के पास, 110001")
    assert a3 == {
        "line1": "मकान 14",
        "landmark": "शिव मंदिर",
        "pincode": "110001",
        "pincode_invalid": False,
    }

    a4 = parse_address("எண் 5 காந்தி தெரு, கோவில் அருகில், 600001")
    assert a4 == {
        "line1": "எண் 5 காந்தி தெரு",
        "landmark": "கோவில்",
        "pincode": "600001",
        "pincode_invalid": False,
    }

    a5 = parse_address("12 MG Road, near City Mall, 56001")
    assert a5["pincode"] is None
    assert a5["pincode_invalid"] is True
    assert a5["line1"] == "12 MG Road"
    assert a5["landmark"] == "City Mall"


# --- llm.py ---

def test_llm_masks_pii_and_parses_strict_json() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-goog-api-key"] == "dummy-key"
        body = json.loads(request.content.decode("utf-8"))
        captured["body"] = body
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [{"text": '{"intent": "wants_prepaid"}'}],
                        }
                    }
                ]
            },
        )

    intent = classify_with_llm(
        "My number is 9876543210, email me@test.com, can I pay via link?",
        api_key="dummy-key",
        model="gemini-test",
        transport=httpx.MockTransport(handler),
    )
    assert intent == "wants_prepaid"
    body = captured["body"]
    assert body["generationConfig"]["temperature"] == 0
    assert body["generationConfig"]["responseMimeType"] == "application/json"
    sent_text = body["contents"][0]["parts"][0]["text"]
    assert "9876543210" not in sent_text
    assert "me@test.com" not in sent_text
    assert "[PHONE]" in sent_text
    assert "[EMAIL]" in sent_text


def test_llm_returns_unclear_on_missing_key_timeout_or_bad_json() -> None:
    assert classify_with_llm("hello", api_key="", model="gemini-test") == "unclear"

    def fail_timeout(_: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timeout")

    assert (
        classify_with_llm(
            "hello",
            api_key="k",
            model="m",
            transport=httpx.MockTransport(fail_timeout),
        )
        == "unclear"
    )

    def bad_json(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": "not-json"}]}}]},
        )

    assert (
        classify_with_llm(
            "hello",
            api_key="k",
            model="m",
            transport=httpx.MockTransport(bad_json),
        )
        == "unclear"
    )

    def bad_intent(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": '{"intent":"invented"}'}]}}]},
        )

    assert (
        classify_with_llm(
            "hello",
            api_key="k",
            model="m",
            transport=httpx.MockTransport(bad_intent),
        )
        == "unclear"
    )
