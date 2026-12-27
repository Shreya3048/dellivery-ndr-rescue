"""Unit tests for TmsClient using httpx.MockTransport."""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest

from app.tms.client import DEFAULT_MAX_REQUESTS, TmsClient, TmsError


def _unique_key() -> str:
    return f"test-key-{uuid.uuid4().hex}"


def test_iter_ndrs_pagination() -> None:
    seen_pages: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer " + key
        seen_pages.append(request.url.params.get("page"))
        page = request.url.params.get("page")
        if page == "1":
            return httpx.Response(
                200,
                json={
                    "data": [{"awb": "AWB1"}, {"awb": "AWB2"}],
                    "page": 1,
                    "per_page": 2,
                    "total": 3,
                    "next_page": 2,
                },
            )
        if page == "2":
            return httpx.Response(
                200,
                json={
                    "data": [{"awb": "AWB3"}],
                    "page": 2,
                    "per_page": 2,
                    "total": 3,
                    "next_page": None,
                },
            )
        raise AssertionError(f"Unexpected page {page}")

    key = _unique_key()
    with TmsClient(
        key,
        base_url="https://tms.example",
        transport=httpx.MockTransport(handler),
    ) as client:
        ndrs = list(client.iter_ndrs(status="open", per_page=2))

    assert [n["awb"] for n in ndrs] == ["AWB1", "AWB2", "AWB3"]
    assert seen_pages == ["1", "2"]


def test_get_ndr_and_is_serviceable_404() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/ndr":
            assert request.url.params.get("awb") == "AWB99"
            return httpx.Response(
                200,
                json={
                    "data": [{"awb": "AWB99", "cod_amount": 500, "status": "open"}],
                    "page": 1,
                    "per_page": 1,
                    "total": 1,
                    "next_page": None,
                },
            )
        if request.url.path == "/v1/pincodes/560001":
            return httpx.Response(200, json={"pincode": "560001", "valid": True, "serviceable": True})
        if request.url.path == "/v1/pincodes/560002":
            return httpx.Response(200, json={"pincode": "560002", "valid": True, "serviceable": False})
        if request.url.path == "/v1/pincodes/123":
            return httpx.Response(200, json={"pincode": "123", "valid": False, "serviceable": True})
        if request.url.path == "/v1/pincodes/000000":
            return httpx.Response(404, json={"error": "not found"})
        raise AssertionError(f"Unexpected URL: {request.url}")

    with TmsClient(
        _unique_key(),
        base_url="https://tms.example",
        transport=httpx.MockTransport(handler),
    ) as client:
        assert client.get_ndr("AWB99") == {"awb": "AWB99", "cod_amount": 500, "status": "open"}
        assert client.is_serviceable("560001") is True
        assert client.is_serviceable("560002") is False
        assert client.is_serviceable("123") is False
        assert client.is_serviceable("000000") is False


def test_retry_on_500_then_success() -> None:
    attempts = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            return httpx.Response(500, json={"error": "boom"})
        return httpx.Response(200, json={"awb": "AWB1", "status": "open", "timeline": []})

    with TmsClient(
        _unique_key(),
        base_url="https://tms.example",
        transport=httpx.MockTransport(handler),
        sleep_fn=sleeps.append,
        rng_fn=lambda a, b: 0.0,
    ) as client:
        shipment = client.get_shipment("AWB1")

    assert shipment["awb"] == "AWB1"
    assert attempts == 3
    assert sleeps == [0.5, 1.0]


def test_retry_after_on_429() -> None:
    attempts = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "4"}, json={"error": "slow down"})
        return httpx.Response(200, json={"awb": "AWB2", "status": "open", "timeline": []})

    with TmsClient(
        _unique_key(),
        base_url="https://tms.example",
        transport=httpx.MockTransport(handler),
        sleep_fn=sleeps.append,
    ) as client:
        shipment = client.get_shipment("AWB2")

    assert shipment["awb"] == "AWB2"
    assert attempts == 2
    assert sleeps == [4.0]


def test_same_idempotency_key_reused_on_retry() -> None:
    seen_keys: list[str] = []
    addr_keys: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        key = request.headers["Idempotency-Key"]
        if request.url.path.endswith("/reattempt"):
            seen_keys.append(key)
            if len(seen_keys) < 3:
                return httpx.Response(502, json={"error": "bad gateway"})
            return httpx.Response(200, json={"ok": True})
        if request.url.path.endswith("/address"):
            addr_keys.append(key)
            if len(addr_keys) == 1:
                raise httpx.ReadTimeout("simulated timeout")
            return httpx.Response(200, json={"ok": True})
        raise AssertionError(f"Unexpected path: {request.url.path}")

    with TmsClient(
        _unique_key(),
        base_url="https://tms.example",
        transport=httpx.MockTransport(handler),
        sleep_fn=lambda _: None,
        rng_fn=lambda a, b: 0.0,
    ) as client:
        res1 = client.reattempt("AWB10", "2026-12-28", "morning", note="call first")
        res2 = client.update_address("AWB10", "12 MG Road", "Near Metro", "Bengaluru", "560001")

    assert res1.ok is True and res1.reconciled is False
    assert seen_keys == [
        "AWB10:reattempt:2026-12-28:morning",
        "AWB10:reattempt:2026-12-28:morning",
        "AWB10:reattempt:2026-12-28:morning",
    ]
    assert res2.ok is True and res2.reconciled is False
    assert len(addr_keys) == 2
    assert addr_keys[0] == addr_keys[1]
    assert addr_keys[0].startswith("AWB10:address:")


def test_lost_response_all_500_reconciles_with_single_booking() -> None:
    """Server records the write once per Idempotency-Key, then drops every response with 500."""
    bookings_by_key: dict[str, dict[str, Any]] = {}
    timeline: list[dict[str, Any]] = []
    seen_keys: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/shipments/AWB77/reattempt":
            idem_key = request.headers["Idempotency-Key"]
            seen_keys.append(idem_key)
            body = json.loads(request.content.decode("utf-8"))
            if idem_key not in bookings_by_key:
                bookings_by_key[idem_key] = body
                timeline.append(
                    {
                        "at": "2026-12-27T12:00:00Z",
                        "event": "reattempt_scheduled",
                        "detail": f"{body['date']} {body['slot']}",
                    }
                )
            # Simulate lost response on every attempt.
            return httpx.Response(500, json={"error": "lost response"})

        if request.method == "GET" and request.url.path == "/v1/shipments/AWB77":
            return httpx.Response(
                200,
                json={
                    "awb": "AWB77",
                    "status": "reattempt_scheduled",
                    "payment_mode": "cod",
                    "next_attempt": None,
                    "opted_out": False,
                    "timeline": timeline,
                },
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url.path}")

    with TmsClient(
        _unique_key(),
        base_url="https://tms.example",
        transport=httpx.MockTransport(handler),
        max_retries=6,
        sleep_fn=lambda _: None,
        rng_fn=lambda a, b: 0.0,
    ) as client:
        result = client.reattempt("AWB77", "2026-12-28", "evening", note="gate 2")

    assert result.ok is True
    assert result.reconciled is True
    assert len(bookings_by_key) == 1
    assert len(timeline) == 1
    assert len(seen_keys) == 7  # 1 initial attempt + 6 retries
    assert set(seen_keys) == {"AWB77:reattempt:2026-12-28:evening"}


def test_lost_response_recovered_on_retry_single_booking() -> None:
    """Server records on attempt 1, returns 500, then returns 200 on retry with dedupe."""
    bookings_by_key: dict[str, dict[str, Any]] = {}
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        idem_key = request.headers["Idempotency-Key"]
        body = json.loads(request.content.decode("utf-8"))
        if idem_key not in bookings_by_key:
            bookings_by_key[idem_key] = body
        if attempts == 1:
            return httpx.Response(500, json={"error": "lost response"})
        return httpx.Response(200, json={"ok": True, "deduped": True})

    with TmsClient(
        _unique_key(),
        base_url="https://tms.example",
        transport=httpx.MockTransport(handler),
        sleep_fn=lambda _: None,
        rng_fn=lambda a, b: 0.0,
    ) as client:
        result = client.reattempt("AWB78", "2026-12-29", "afternoon")

    assert result.ok is True
    assert result.reconciled is False
    assert attempts == 2
    assert len(bookings_by_key) == 1


def test_non_retryable_4xx_raises_tms_error_without_retry() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(422, json={"error": "invalid slot"})

    with TmsClient(
        _unique_key(),
        base_url="https://tms.example",
        transport=httpx.MockTransport(handler),
        sleep_fn=lambda _: None,
    ) as client:
        with pytest.raises(TmsError) as exc_info:
            client.reattempt("AWB55", "2026-12-28", "midnight")

    assert exc_info.value.status_code == 422
    assert attempts == 1


def test_rate_limiter_shared_across_instances_for_same_key() -> None:
    now = [0.0]
    sleeps: list[float] = []

    def fake_monotonic() -> float:
        return now[0]

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"awb": "AWB1", "status": "open", "timeline": []})

    shared_key = _unique_key()
    transport = httpx.MockTransport(handler)
    with (
        TmsClient(
            shared_key,
            base_url="https://tms.example",
            transport=transport,
            monotonic_fn=fake_monotonic,
            sleep_fn=fake_sleep,
        ) as client_a,
        TmsClient(
            shared_key,
            base_url="https://tms.example",
            transport=transport,
            monotonic_fn=fake_monotonic,
            sleep_fn=fake_sleep,
        ) as client_b,
    ):
        for i in range(DEFAULT_MAX_REQUESTS + 1):
            client = client_a if i % 2 == 0 else client_b
            client.get_shipment("AWB1")

    assert len(sleeps) == 1
    assert sleeps[0] == pytest.approx(60.0)


def test_reconcile_real_sandbox_prepaid_and_opt_out_shapes() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(500, json={"error": "lost"})
        if request.url.path == "/v1/shipments/AWB_PP":
            return httpx.Response(
                200,
                json={
                    "awb": "AWB_PP",
                    "status": "NDR",
                    "payment_mode": "PREPAID_PENDING",
                    "opted_out": False,
                    "timeline": [{"at": "2026-12-27T15:00:00Z", "event": "PAYMENT_LINK_SENT", "detail": "https://pay.example"}],
                },
            )
        if request.url.path == "/v1/shipments/AWB_OO":
            return httpx.Response(
                200,
                json={
                    "awb": "AWB_OO",
                    "status": "NDR",
                    "payment_mode": "COD",
                    "opted_out": False,
                    "timeline": [{"at": "2026-12-27T15:00:00Z", "event": "CUSTOMER_OPTED_OUT", "detail": ""}],
                },
            )
        raise AssertionError(f"Unexpected {request.method} {request.url.path}")

    with TmsClient(
        _unique_key(),
        base_url="https://tms.example",
        transport=httpx.MockTransport(handler),
        max_retries=0,
        sleep_fn=lambda _: None,
    ) as client:
        pp = client.set_prepaid("AWB_PP")
        assert pp.ok is True and pp.reconciled is True
        oo = client.opt_out("AWB_OO")
        assert oo.ok is True and oo.reconciled is True


def test_closed_http_client_is_recreated_and_engine_write_succeeds(tmp_path) -> None:
    """Regression test: closing TmsClient's httpx.Client after start must not break later writes."""
    from datetime import date

    from app import db
    from app.agent.engine import STATE_DONE, ConversationEngine

    writes: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/shipments/AWB_REOPEN/reattempt":
            writes.append(request.headers["Idempotency-Key"])
            return httpx.Response(200, json={"awb": "AWB_REOPEN", "status": "REATTEMPT_SCHEDULED"})
        return httpx.Response(200, json={"awb": "AWB_REOPEN", "status": "NDR", "timeline": []})

    db_path = tmp_path / "reopen.db"
    db.init_db(db_path)

    key = _unique_key()
    transport = httpx.MockTransport(handler)
    tms = TmsClient(key, base_url="https://tms.example", transport=transport)
    engine = ConversationEngine(
        tms_client_factory=lambda _k: tms,
        llm_classifier=lambda _t: "unclear",
        today_fn=lambda: date(2026, 12, 28),
        db_path=db_path,
    )
    ndr = {
        "awb": "AWB_REOPEN",
        "brand": "Acme",
        "reason_code": "CUSTOMER_NOT_REACHABLE",
        "cod_amount": 399,
        "customer": {"name": "Test", "phone": "9000000000", "preferred_language": None},
        "address": {"line1": "1 St", "city": "Bengaluru", "pincode": "560038"},
    }
    conv, _ = engine.start_conversation(ndr, tms_client=tms, tms_api_key=key)

    # First trigger client creation, then explicitly close the underlying httpx.Client.
    tms.get_shipment("AWB_REOPEN")
    assert tms._client is not None
    tms._client.close()
    assert tms._client.is_closed is True

    # Confirming turn must still recreate the httpx.Client and complete the TMS write.
    engine.handle(conv, "kal subah bhej do")
    engine.handle(conv, "haa kr do")

    assert writes == ["AWB_REOPEN:reattempt:2026-12-29:morning"]
    assert db.get_conversation(conv["id"], db_path=db_path)["state"] == STATE_DONE
