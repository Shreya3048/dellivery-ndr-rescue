"""Quick smoke script to inspect real TMS sandbox response shapes.

Prints structural JSON shapes (keys + masked leaf values for PII fields) so we
can verify field assumptions without dumping secrets or personal data.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

# Allow running directly as `python scripts/tms_smoke.py`.
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import get_settings
from app.tms.client import TmsClient

_PII_KEYS = {"name", "phone", "line1", "landmark", "address", "email"}


def _describe_shape(value: Any, key_name: str = "") -> Any:
    if isinstance(value, dict):
        return {k: _describe_shape(v, k) for k, v in value.items()}
    if isinstance(value, list):
        if not value:
            return []
        return [_describe_shape(value[0], key_name)]
    if key_name.lower() in _PII_KEYS and isinstance(value, str):
        return f"<redacted:{type(value).__name__} len={len(value)}>"
    return f"<{type(value).__name__}>={value!r}" if isinstance(value, (bool, int, float, type(None))) else f"<{type(value).__name__}>"


def main() -> None:
    cfg = get_settings()
    if not cfg.tms_api_key or not cfg.tms_base_url:
        raise SystemExit("Set TMS_BASE_URL and TMS_API_KEY in .env before running.")

    with TmsClient(cfg.tms_api_key, base_url=cfg.tms_base_url) as client:
        # 1. Raw page 1 of GET /v1/ndr?status=open&page=1&per_page=2
        raw_page = client._request(
            "GET",
            "/v1/ndr",
            params={"status": "open", "page": 1, "per_page": 2},
        ).json()
        print("=== RAW PAGE SHAPE (/v1/ndr?status=open&page=1&per_page=2) ===")
        print(json.dumps(_describe_shape(raw_page), indent=2))

        ndr = next(client.iter_ndrs(status="open", per_page=5), None)
        if ndr is None:
            print("No open NDRs returned.")
            return

        awb = str(ndr.get("awb", ""))
        print(f"\n=== FIRST OPEN NDR (awb={awb}) ===")
        print(json.dumps(_describe_shape(ndr), indent=2))

        # 2. Single NDR via ?awb=
        raw_single = client._request("GET", "/v1/ndr", params={"awb": awb}).json()
        print(f"\n=== SINGLE NDR SHAPE (/v1/ndr?awb={awb}) ===")
        print(json.dumps(_describe_shape(raw_single), indent=2))

        # 3. Shipment + timeline
        shipment = client.get_shipment(awb)
        print(f"\n=== SHIPMENT SHAPE (/v1/shipments/{awb}) ===")
        print(json.dumps(_describe_shape(shipment), indent=2))

        # 4. Pincode check (use NDR pincode if available, else 560001)
        address = ndr.get("address") if isinstance(ndr.get("address"), dict) else {}
        pincode = str(address.get("pincode") or "560001")
        raw_pin_resp = client._request("GET", f"/v1/pincodes/{pincode}", allow_404=True)
        print(f"\n=== PINCODE SHAPE (/v1/pincodes/{pincode}) status={raw_pin_resp.status_code} ===")
        if raw_pin_resp.content:
            print(json.dumps(_describe_shape(raw_pin_resp.json()), indent=2))
        print(f"is_serviceable({pincode}) -> {client.is_serviceable(pincode)}")

        # 5. Also probe a likely invalid pincode
        raw_bad = client._request("GET", "/v1/pincodes/000000", allow_404=True)
        print(f"\n=== BAD PINCODE (/v1/pincodes/000000) status={raw_bad.status_code} ===")
        if raw_bad.content:
            print(raw_bad.text[:300])
        print(f"is_serviceable(000000) -> {client.is_serviceable('000000')}")


if __name__ == "__main__":
    main()
