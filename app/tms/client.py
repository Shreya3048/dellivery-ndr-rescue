"""Thread-safe, rate-limited HTTP client for the Dellivery TMS sandbox API."""

from __future__ import annotations

import hashlib
import json
import logging
import random
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from app.agent.pii import mask_pii
from app.config import get_settings

logger = logging.getLogger(__name__)

# Stay safely under the sandbox's 30 requests/minute per-key ceiling.
DEFAULT_MAX_REQUESTS = 28
DEFAULT_WINDOW_SECONDS = 60.0
DEFAULT_TIMEOUT_SECONDS = 15.0
DEFAULT_MAX_RETRIES = 6
_BACKOFF_BASE_SECONDS = 0.5
_BACKOFF_CAP_SECONDS = 16.0
_MAX_JITTER_SECONDS = 0.5


class TmsError(RuntimeError):
    """Raised on non-retryable 4xx responses or invalid client responses."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        body: str | None = None,
        awb: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.body = body
        self.awb = awb


@dataclass(frozen=True)
class WriteResult:
    """Outcome of a TMS write call, including post-failure reconciliation."""

    ok: bool
    reconciled: bool = False
    idempotency_key: str = ""
    data: dict[str, Any] | None = None
    error: str | None = None


class _SlidingWindowRateLimiter:
    """Thread-safe sliding-window limiter shared per API key."""

    def __init__(
        self,
        max_requests: int = DEFAULT_MAX_REQUESTS,
        window_seconds: float = DEFAULT_WINDOW_SECONDS,
        *,
        monotonic_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._max_requests = max_requests
        self._window_seconds = window_seconds
        self._monotonic = monotonic_fn
        self._sleep = sleep_fn
        self._timestamps: deque[float] = deque()
        self._lock = threading.Lock()

    def acquire(self) -> None:
        while True:
            with self._lock:
                now = self._monotonic()
                cutoff = now - self._window_seconds
                while self._timestamps and self._timestamps[0] <= cutoff:
                    self._timestamps.popleft()
                if len(self._timestamps) < self._max_requests:
                    self._timestamps.append(now)
                    return
                wait_seconds = self._window_seconds - (now - self._timestamps[0])
            # Sleep outside the lock so other threads can inspect/progress cleanly.
            self._sleep(max(wait_seconds, 0.01))


_LIMITERS_LOCK = threading.Lock()
_LIMITERS_BY_KEY_HASH: dict[str, _SlidingWindowRateLimiter] = {}


def _get_rate_limiter(
    api_key: str,
    *,
    monotonic_fn: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> _SlidingWindowRateLimiter:
    # Hash the key so raw bearer tokens are not retained in global dict keys.
    key_hash = hashlib.sha256(api_key.encode("utf-8")).hexdigest()
    with _LIMITERS_LOCK:
        limiter = _LIMITERS_BY_KEY_HASH.get(key_hash)
        if limiter is None:
            limiter = _SlidingWindowRateLimiter(
                monotonic_fn=monotonic_fn,
                sleep_fn=sleep_fn,
            )
            _LIMITERS_BY_KEY_HASH[key_hash] = limiter
        return limiter


def _parse_retry_after(header_value: str | None) -> float | None:
    if not header_value:
        return None
    stripped = header_value.strip()
    try:
        return max(0.0, float(stripped))
    except ValueError:
        pass
    try:
        target = parsedate_to_datetime(stripped)
        if target.tzinfo is None:
            target = target.replace(tzinfo=timezone.utc)
        delta = (target - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, delta)
    except (TypeError, ValueError, OverflowError):
        return None


def _stable_hash(payload: Any, length: int = 16) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:length]


def _extract_ndr_list(payload: Any) -> list[dict[str, Any]]:
    """Extract NDR records from the verified ``{"data": [...]}`` envelope."""
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
    return []


def _extract_timeline(shipment: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract timeline entries (``{"at", "event", "detail"}``) from a shipment."""
    timeline = shipment.get("timeline")
    if isinstance(timeline, list):
        return [entry for entry in timeline if isinstance(entry, dict)]
    return []


def _entry_text(entry: dict[str, Any]) -> str:
    return f"{entry.get('event', '')} {entry.get('detail', '')}".lower()


def _reconcile_reattempt(shipment: dict[str, Any], date: str, slot: str) -> bool:
    date_l = date.lower()
    slot_l = slot.lower()
    next_attempt = shipment.get("next_attempt")
    if next_attempt is not None:
        na_text = json.dumps(next_attempt, sort_keys=True, ensure_ascii=False).lower()
        if date_l in na_text and slot_l in na_text:
            return True
    for entry in _extract_timeline(shipment):
        text = _entry_text(entry)
        if "reattempt" in text and date_l in text and slot_l in text:
            return True
    return False


def _reconcile_address(shipment: dict[str, Any], pincode: str, line1: str) -> bool:
    pin_l = pincode.strip().lower()
    line1_l = line1.strip().lower()
    address = shipment.get("address")
    if isinstance(address, dict):
        addr_pin = str(address.get("pincode", "")).strip().lower()
        addr_line1 = str(address.get("line1", "")).strip().lower()
        if pin_l and line1_l and addr_pin == pin_l and addr_line1 == line1_l:
            return True
    for entry in _extract_timeline(shipment):
        text = _entry_text(entry)
        if "address" in text and (pin_l in text or (line1_l and line1_l in text)):
            return True
    return False


def _reconcile_prepaid(shipment: dict[str, Any]) -> bool:
    if "prepaid" in str(shipment.get("payment_mode", "")).lower():
        return True
    for entry in _extract_timeline(shipment):
        text = _entry_text(entry)
        if "prepaid" in text or "payment_link" in text or "payment" in text:
            return True
    return False


def _reconcile_rto(shipment: dict[str, Any]) -> bool:
    if "rto" in str(shipment.get("status", "")).lower():
        return True
    for entry in _extract_timeline(shipment):
        if "rto" in _entry_text(entry):
            return True
    return False


def _reconcile_opt_out(shipment: dict[str, Any]) -> bool:
    if bool(shipment.get("opted_out")):
        return True
    for entry in _extract_timeline(shipment):
        text = _entry_text(entry)
        if any(tok in text for tok in ("opted_out", "opted out", "opt_out", "opt-out", "opt out")):
            return True
    return False


class TmsClient:
    """Synchronous client for reading NDRs/shipments and performing idempotent writes."""

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        max_retries: int = DEFAULT_MAX_RETRIES,
        transport: httpx.BaseTransport | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
        rng_fn: Callable[[float, float], float] = random.uniform,
    ) -> None:
        if not api_key or not api_key.strip():
            raise ValueError("api_key must be non-empty")

        cfg = get_settings()
        resolved_base = (base_url if base_url is not None else cfg.tms_base_url).strip().rstrip("/")
        if not resolved_base:
            raise ValueError("TMS_BASE_URL must be configured or passed as base_url")

        self._api_key = api_key.strip()
        self._base_url = resolved_base
        self._timeout = timeout
        self._transport = transport
        self._max_retries = max_retries
        self._sleep = sleep_fn
        self._rng = rng_fn
        self._limiter = _get_rate_limiter(
            self._api_key,
            monotonic_fn=monotonic_fn,
            sleep_fn=sleep_fn,
        )
        # Lazy httpx.Client guarded by a lock so closed clients are transparently recreated
        # before any request (never failing with "client has been closed").
        self._client_lock = threading.Lock()
        self._client: httpx.Client | None = None

    def _ensure_client(self) -> httpx.Client:
        with self._client_lock:
            if self._client is None or self._client.is_closed:
                self._client = httpx.Client(
                    base_url=self._base_url,
                    timeout=self._timeout,
                    headers={"Authorization": f"Bearer {self._api_key}"},
                    transport=self._transport,
                )
            return self._client

    def close(self) -> None:
        with self._client_lock:
            if self._client is not None and not self._client.is_closed:
                self._client.close()
            self._client = None

    def __enter__(self) -> TmsClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _backoff_delay(self, attempt: int) -> float:
        base = min(_BACKOFF_CAP_SECONDS, _BACKOFF_BASE_SECONDS * (2**attempt))
        return base + self._rng(0.0, _MAX_JITTER_SECONDS)

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        awb: str | None = None,
        allow_404: bool = False,
    ) -> httpx.Response:
        last_error: str | None = None
        last_status: int | None = None

        for attempt in range(self._max_retries + 1):
            self._limiter.acquire()
            http_client = self._ensure_client()
            try:
                response = http_client.request(
                    method,
                    path,
                    params=params,
                    json=json_body,
                    headers=headers,
                )
            except httpx.TransportError as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                logger.warning(
                    "TMS transport error method=%s path=%s awb=%s attempt=%d/%d error=%s",
                    method,
                    path,
                    awb,
                    attempt + 1,
                    self._max_retries + 1,
                    type(exc).__name__,
                )
                if attempt < self._max_retries:
                    self._sleep(self._backoff_delay(attempt))
                    continue
                raise TmsError(
                    f"TMS transport failed after {self._max_retries + 1} attempts: {last_error}",
                    awb=awb,
                ) from exc

            status = response.status_code
            if status == 404 and allow_404:
                return response

            if status == 429:
                retry_after = _parse_retry_after(response.headers.get("Retry-After"))
                delay = retry_after if retry_after is not None else self._backoff_delay(attempt)
                last_status = status
                last_error = f"HTTP 429 rate limited"
                logger.warning(
                    "TMS 429 method=%s path=%s awb=%s attempt=%d/%d wait=%.2fs",
                    method,
                    path,
                    awb,
                    attempt + 1,
                    self._max_retries + 1,
                    delay,
                )
                if attempt < self._max_retries:
                    self._sleep(delay)
                    continue
                raise TmsError(
                    f"TMS rate limit persisted after {self._max_retries + 1} attempts",
                    status_code=status,
                    body=response.text,
                    awb=awb,
                )

            if 500 <= status < 600:
                last_status = status
                last_error = f"HTTP {status}"
                logger.warning(
                    "TMS 5xx method=%s path=%s awb=%s status=%d attempt=%d/%d",
                    method,
                    path,
                    awb,
                    status,
                    attempt + 1,
                    self._max_retries + 1,
                )
                if attempt < self._max_retries:
                    self._sleep(self._backoff_delay(attempt))
                    continue
                logger.warning(
                    "TMS 5xx exhausted method=%s path=%s awb=%s status=%d body=%s",
                    method,
                    path,
                    awb,
                    status,
                    mask_pii(response.text[:500]),
                )
                raise TmsError(
                    f"TMS server error {status} after {self._max_retries + 1} attempts",
                    status_code=status,
                    body=response.text,
                    awb=awb,
                )

            if 400 <= status < 500:
                logger.warning(
                    "TMS client error method=%s path=%s awb=%s status=%d body=%s",
                    method,
                    path,
                    awb,
                    status,
                    mask_pii(response.text[:500]),
                )
                raise TmsError(
                    f"TMS client error HTTP {status} on {method} {path}",
                    status_code=status,
                    body=response.text,
                    awb=awb,
                )

            return response

        raise TmsError(
            f"TMS request failed: {last_error}",
            status_code=last_status,
            awb=awb,
        )

    def _safe_json(self, response: httpx.Response, *, awb: str | None = None) -> Any:
        try:
            return response.json()
        except ValueError as exc:
            raise TmsError(
                f"TMS returned non-JSON body (HTTP {response.status_code})",
                status_code=response.status_code,
                body=response.text,
                awb=awb,
            ) from exc

    def _write(
        self,
        awb: str,
        path: str,
        payload: dict[str, Any],
        idempotency_key: str,
        reconcile_fn: Callable[[dict[str, Any]], bool],
    ) -> WriteResult:
        headers = {"Idempotency-Key": idempotency_key}
        try:
            response = self._request(
                "POST",
                path,
                json_body=payload,
                headers=headers,
                awb=awb,
            )
            data = self._safe_json(response, awb=awb) if response.content else {}
            return WriteResult(
                ok=True,
                reconciled=False,
                idempotency_key=idempotency_key,
                data=data if isinstance(data, dict) else {"value": data},
            )
        except TmsError as exc:
            # Non-retryable 4xx (except 429) means the write was definitively rejected.
            if exc.status_code is not None and 400 <= exc.status_code < 500 and exc.status_code != 429:
                raise

            # For lost responses / exhausted 5xx / transport errors, inspect the shipment
            # timeline before reporting failure so we never double-book a write that landed.
            logger.warning(
                "TMS write exhausted retries awb=%s key=%s; reconciling via get_shipment",
                awb,
                idempotency_key,
            )
            try:
                shipment = self.get_shipment(awb)
            except TmsError as rec_exc:
                return WriteResult(
                    ok=False,
                    reconciled=False,
                    idempotency_key=idempotency_key,
                    error=f"write failed ({exc}); reconcile failed ({rec_exc})",
                )

            if reconcile_fn(shipment):
                logger.info(
                    "TMS write reconciled as applied awb=%s key=%s",
                    awb,
                    idempotency_key,
                )
                return WriteResult(
                    ok=True,
                    reconciled=True,
                    idempotency_key=idempotency_key,
                    data=shipment,
                )
            return WriteResult(
                ok=False,
                reconciled=False,
                idempotency_key=idempotency_key,
                error=f"{exc} body={mask_pii(str(exc.body or '')[:300])}",
            )

    def iter_ndrs(self, status: str = "open", per_page: int = 50) -> Iterator[dict[str, Any]]:
        """Yield NDR events across all pages until next_page is null."""
        page = 1
        while True:
            response = self._request(
                "GET",
                "/v1/ndr",
                params={"status": status, "page": page, "per_page": per_page},
            )
            payload = self._safe_json(response)
            items = _extract_ndr_list(payload)
            yield from items

            if not isinstance(payload, dict):
                break
            next_page = payload.get("next_page")
            if next_page is None:
                break
            page = int(next_page)

    def get_ndr(self, awb: str) -> dict[str, Any] | None:
        """Fetch a single NDR event by AWB using GET /v1/ndr?awb=..."""
        response = self._request("GET", "/v1/ndr", params={"awb": awb}, awb=awb)
        payload = self._safe_json(response, awb=awb)
        items = _extract_ndr_list(payload)
        if items:
            for item in items:
                if item.get("awb") == awb:
                    return item
            return items[0]
        return None

    def get_shipment(self, awb: str) -> dict[str, Any]:
        """Fetch shipment details, status, and timeline for an AWB."""
        response = self._request("GET", f"/v1/shipments/{awb}", awb=awb)
        payload = self._safe_json(response, awb=awb)
        if not isinstance(payload, dict):
            raise TmsError(
                f"Unexpected shipment payload type: {type(payload).__name__}",
                status_code=response.status_code,
                awb=awb,
            )
        return payload

    def is_serviceable(self, pincode: str) -> bool:
        """Check pincode serviceability; 404 or invalid/unserviceable returns False."""
        clean_pin = pincode.strip()
        response = self._request(
            "GET",
            f"/v1/pincodes/{clean_pin}",
            allow_404=True,
        )
        if response.status_code == 404:
            return False
        payload = self._safe_json(response)
        if not isinstance(payload, dict):
            return False
        return bool(payload.get("valid", False) and payload.get("serviceable", False))

    def reattempt(
        self,
        awb: str,
        date: str,
        slot: str,
        note: str = "",
    ) -> WriteResult:
        """Schedule a delivery re-attempt with a deterministic idempotency key."""
        clean_date = date.strip()
        clean_slot = slot.strip().lower()
        key = f"{awb}:reattempt:{clean_date}:{clean_slot}"
        payload = {"date": clean_date, "slot": clean_slot, "note": note}
        return self._write(
            awb,
            f"/v1/shipments/{awb}/reattempt",
            payload,
            key,
            lambda shipment: _reconcile_reattempt(shipment, clean_date, clean_slot),
        )

    def update_address(
        self,
        awb: str,
        line1: str,
        landmark: str,
        city: str,
        pincode: str,
    ) -> WriteResult:
        """Update shipment delivery address with a deterministic hash-based key."""
        payload = {
            "line1": line1.strip(),
            "landmark": landmark.strip(),
            "city": city.strip(),
            "pincode": pincode.strip(),
        }
        addr_hash = _stable_hash(
            {k: v.lower() for k, v in payload.items()},
            length=16,
        )
        key = f"{awb}:address:{addr_hash}"
        return self._write(
            awb,
            f"/v1/shipments/{awb}/address",
            payload,
            key,
            lambda shipment: _reconcile_address(shipment, payload["pincode"], payload["line1"]),
        )

    def set_prepaid(self, awb: str) -> WriteResult:
        """Switch a shipment payment mode to prepaid."""
        key = f"{awb}:payment-mode:prepaid"
        return self._write(
            awb,
            f"/v1/shipments/{awb}/payment-mode",
            {"mode": "prepaid"},
            key,
            _reconcile_prepaid,
        )

    def mark_rto(self, awb: str, reason: str) -> WriteResult:
        """Mark a shipment for return-to-origin (RTO)."""
        clean_reason = reason.strip()
        reason_hash = _stable_hash(clean_reason.lower(), length=12)
        key = f"{awb}:rto:{reason_hash}"
        return self._write(
            awb,
            f"/v1/shipments/{awb}/rto",
            {"reason": clean_reason},
            key,
            _reconcile_rto,
        )

    def opt_out(self, awb: str) -> WriteResult:
        """Record a customer opt-out for a shipment."""
        key = f"{awb}:opt-out"
        return self._write(
            awb,
            f"/v1/shipments/{awb}/opt-out",
            {},
            key,
            _reconcile_opt_out,
        )
