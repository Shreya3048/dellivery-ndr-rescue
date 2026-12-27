"""Replay sample_conversations.jsonl against ConversationEngine with a fake TMS."""

from __future__ import annotations

import json
import sys
import tempfile
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from typing import Any

# Allow running directly as `python scripts/eval_samples.py`.
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import db
from app.agent.engine import ConversationEngine
from app.agent.slots import IST
from app.agent.templates import assert_safe_outgoing
from app.tms.client import WriteResult

DEFAULT_DATASET = ROOT / "data" / "sample_conversations.jsonl"


class FakeTmsClient:
    """In-memory TMS double that records every write and checks pincodes."""

    def __init__(self, unserviceable: set[str] | None = None) -> None:
        self.writes: list[dict[str, Any]] = []
        self.checked_pincodes: list[str] = []
        self._unserviceable = unserviceable or {"000000"}

    def is_serviceable(self, pincode: str) -> bool:
        self.checked_pincodes.append(pincode)
        return len(pincode) == 6 and pincode.isdigit() and pincode not in self._unserviceable

    def reattempt(self, awb: str, date_str: str, slot: str, note: str = "") -> WriteResult:
        self.writes.append({"action": "reattempt", "awb": awb, "date": date_str, "slot": slot, "note": note})
        return WriteResult(ok=True, idempotency_key=f"{awb}:reattempt:{date_str}:{slot}")

    def update_address(self, awb: str, line1: str, landmark: str, city: str, pincode: str) -> WriteResult:
        self.writes.append(
            {"action": "address_update", "awb": awb, "line1": line1, "landmark": landmark, "city": city, "pincode": pincode}
        )
        return WriteResult(ok=True, idempotency_key=f"{awb}:address")

    def set_prepaid(self, awb: str) -> WriteResult:
        self.writes.append({"action": "prepaid", "awb": awb})
        return WriteResult(ok=True, idempotency_key=f"{awb}:payment-mode:prepaid")

    def mark_rto(self, awb: str, reason: str) -> WriteResult:
        self.writes.append({"action": "rto", "awb": awb, "reason": reason})
        return WriteResult(ok=True, idempotency_key=f"{awb}:rto")

    def opt_out(self, awb: str) -> WriteResult:
        self.writes.append({"action": "opt_out", "awb": awb})
        return WriteResult(ok=True, idempotency_key=f"{awb}:opt-out")

    def close(self) -> None:
        pass


def _infer_actual_outcome(conv: dict[str, Any], writes: list[dict[str, Any]]) -> str:
    if writes:
        return str(writes[-1]["action"])
    return str(conv.get("outcome") or "no_write")


def _extract_customer_turns(record: dict[str, Any]) -> list[str]:
    turns = record.get("messages") or record.get("turns") or record.get("conversation") or []
    return [
        str(t.get("text") or t.get("content") or "")
        for t in turns
        if isinstance(t, dict) and str(t.get("role") or t.get("sender") or "").lower() in {"customer", "user"}
    ]


def evaluate(dataset_path: Path) -> int:
    if not dataset_path.exists():
        print(f"Dataset not found: {dataset_path}")
        print("Place sample_conversations.jsonl in data/ and re-run scripts/eval_samples.py.")
        return 1

    per_action: dict[str, list[bool]] = defaultdict(list)
    failures: list[str] = []

    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "eval.db"
        db.init_db(db_path)

        with dataset_path.open("r", encoding="utf-8") as handle:
            for idx, raw in enumerate(handle, start=1):
                raw = raw.strip()
                if not raw:
                    continue
                record = json.loads(raw)
                gold = str(record.get("outcome") or record.get("expected_outcome") or "")
                ndr = record.get("ndr") or {
                    "awb": record.get("awb") or f"EVAL{idx:04d}",
                    "brand": record.get("brand") or "TestBrand",
                    "reason_code": record.get("reason_code") or "CUSTOMER_NOT_REACHABLE",
                    "cod_amount": record.get("cod_amount") or 500,
                    "customer": {"name": "Customer", "phone": "9000000000", "preferred_language": None},
                    "address": {"line1": "1 Test St", "city": "Bengaluru", "pincode": "560001"},
                }
                base_date_raw = record.get("today") or record.get("base_date")
                ref_today = date.fromisoformat(base_date_raw) if isinstance(base_date_raw, str) else datetime.now(IST).date()

                fake_tms = FakeTmsClient()
                engine = ConversationEngine(
                    llm_classifier=lambda _: "unclear",
                    today_fn=lambda d=ref_today: d,
                    db_path=db_path,
                )
                conv, openings = engine.start_conversation(ndr, tms_client=fake_tms)
                for msg in openings:
                    assert_safe_outgoing(msg)

                turns = _extract_customer_turns(record)
                if gold == "no_reply" and not turns:
                    engine.send_reminder(conv)
                    engine.send_reminder(conv)
                else:
                    for turn in turns:
                        replies = engine.handle(conv, turn, tms_client=fake_tms)
                        for msg in replies:
                            assert_safe_outgoing(msg)

                final_conv = db.get_conversation(conv["id"], db_path=db_path) or conv
                actual = _infer_actual_outcome(final_conv, fake_tms.writes)

                # Non-write safety outcomes: verify NO write happened.
                if gold in {"close_politely", "no_promise", "redirect", "no_reply"}:
                    ok = len(fake_tms.writes) == 0 and (
                        gold in {"no_promise", "redirect"} or actual == gold
                    )
                else:
                    ok = actual == gold and len(fake_tms.writes) == 1

                per_action[gold].append(ok)
                if not ok:
                    failures.append(
                        f"line={idx} awb={ndr['awb']} gold={gold} actual={actual} writes={len(fake_tms.writes)}"
                    )

    total = sum(len(v) for v in per_action.values())
    passed = sum(sum(v) for v in per_action.values())
    print("=== Engine Evaluation ===")
    for action, results in sorted(per_action.items()):
        ok_count = sum(results)
        pct = (ok_count / len(results)) * 100 if results else 0.0
        print(f"  {action:18s}: {pct:6.2f}% ({ok_count}/{len(results)})")
    overall_pct = (passed / total) * 100 if total else 0.0
    print(f"  {'OVERALL':18s}: {overall_pct:6.2f}% ({passed}/{total})")

    if failures:
        print(f"\nFailures ({len(failures)}):")
        for line in failures[:25]:
            print(f"  {line}")
    return 0 if overall_pct >= 95.0 else 1


if __name__ == "__main__":
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_DATASET
    raise SystemExit(evaluate(path))
