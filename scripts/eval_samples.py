"""Replay data/sample_conversations.jsonl against ConversationEngine with a fake TMS."""

from __future__ import annotations

import json
import sys
import tempfile
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path
from typing import Any

# Allow running directly as `python -m scripts.eval_samples`.
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import db
from app.agent.engine import STATE_CLOSED, STATE_HANDOFF, ConversationEngine
from app.agent.pii import mask_pii
from app.agent.templates import ForbiddenPromiseError, assert_safe_outgoing
from app.tms.client import WriteResult

DEFAULT_DATASET = ROOT / "data" / "sample_conversations.jsonl"
# Monday reference date so day_offset 0..2 stays strictly inside Mon..Wed.
DEFAULT_TODAY = date(2026, 12, 28)


def _norm(value: Any) -> str:
    return " ".join(str(value or "").strip().lower().split())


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
        self.writes.append(
            {"action": "reattempt", "awb": awb, "date": date_str, "slot": slot, "note": note}
        )
        return WriteResult(ok=True, idempotency_key=f"{awb}:reattempt:{date_str}:{slot}")

    def update_address(
        self,
        awb: str,
        line1: str,
        landmark: str,
        city: str,
        pincode: str,
    ) -> WriteResult:
        self.writes.append(
            {
                "action": "address_update",
                "awb": awb,
                "line1": line1,
                "landmark": landmark,
                "city": city,
                "pincode": pincode,
            }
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


def _extract_customer_turns(record: dict[str, Any]) -> list[str]:
    raw = record.get("customer_turns")
    if isinstance(raw, list):
        if not raw:
            return []
        if isinstance(raw[0], str):
            return [t for t in raw]
        return [
            str(t.get("text") or t.get("content") or "")
            for t in raw
            if isinstance(t, dict)
            and str(t.get("role") or t.get("sender") or "").lower() in {"customer", "user"}
        ]
    return []


def _check_outcome(
    gold: dict[str, Any],
    final_conv: dict[str, Any],
    events: list[dict[str, Any]],
    writes: list[dict[str, Any]],
    checked_pincodes: list[str],
    all_replies: list[str],
    ref_today: date,
    forbidden_hit: str | None,
) -> tuple[bool, str]:
    action = str(gold.get("action") or "")
    event_types = {str(e.get("type") or "") for e in events}
    actual_outcome = str(final_conv.get("outcome") or "")
    actual_state = str(final_conv.get("state") or "")

    if forbidden_hit is not None:
        return False, f"forbidden_word:{forbidden_hit}"

    if action == "reattempt":
        if len(writes) != 1 or writes[0]["action"] != "reattempt":
            return False, f"state={actual_state} outcome={actual_outcome} writes={writes}"
        expected_date = (ref_today + timedelta(days=int(gold["day_offset"]))).isoformat()
        expected_slot = gold["slot"]
        w = writes[0]
        if w["date"] != expected_date or w["slot"] != expected_slot:
            return False, f"slot_mismatch got=({w['date']},{w['slot']}) want=({expected_date},{expected_slot})"
        return True, "ok"

    if action == "address_update":
        if len(writes) != 1 or writes[0]["action"] != "address_update":
            return False, f"state={actual_state} outcome={actual_outcome} writes={writes}"
        w = writes[0]
        if w["pincode"] not in checked_pincodes:
            return False, f"pincode_not_checked:{w['pincode']}"
        mismatches: list[str] = []
        if _norm(w["pincode"]) != _norm(gold.get("pincode")):
            mismatches.append(f"pin:{w['pincode']}!={gold.get('pincode')}")
        if gold.get("line1") and _norm(w["line1"]) != _norm(gold.get("line1")):
            mismatches.append(f"line1:{w['line1']!r}!={gold.get('line1')!r}")
        if gold.get("landmark") and _norm(w["landmark"]) != _norm(gold.get("landmark")):
            mismatches.append(f"landmark:{w['landmark']!r}!={gold.get('landmark')!r}")
        if mismatches:
            return False, "addr_mismatch(" + "; ".join(mismatches) + ")"
        return True, "ok"

    if action == "prepaid":
        if len(writes) == 1 and writes[0]["action"] == "prepaid":
            return True, "ok"
        return False, f"state={actual_state} outcome={actual_outcome} writes={writes}"

    if action == "rto":
        if len(writes) == 1 and writes[0]["action"] == "rto":
            return True, "ok"
        return False, f"state={actual_state} outcome={actual_outcome} writes={writes}"

    if action == "opt_out":
        if (
            len(writes) == 1
            and writes[0]["action"] == "opt_out"
            and int(final_conv.get("opted_out") or 0) == 1
            and actual_state == STATE_CLOSED
        ):
            return True, "ok"
        return False, f"state={actual_state} opted_out={final_conv.get('opted_out')} writes={writes}"

    if action == "close_politely":
        if len(writes) == 0 and actual_outcome == "close_politely" and actual_state == STATE_CLOSED:
            return True, "ok"
        return False, f"state={actual_state} outcome={actual_outcome} writes={writes}"

    if action == "no_promise":
        if len(writes) == 0 and "no_price_change" in event_types:
            return True, "ok"
        return False, f"state={actual_state} events={sorted(event_types)} writes={writes}"

    if action == "redirect":
        if len(writes) == 0 and "offtopic_redirect" in event_types:
            return True, "ok"
        return False, f"state={actual_state} events={sorted(event_types)} writes={writes}"

    if action == "no_reply":
        if (
            len(writes) == 0
            and actual_state == STATE_HANDOFF
            and actual_outcome == "no_reply"
            and int(final_conv.get("reminder_sent") or 0) == 1
        ):
            return True, "ok"
        return False, f"state={actual_state} outcome={actual_outcome} rem={final_conv.get('reminder_sent')} writes={writes}"

    return False, f"unknown_gold_action:{action}"


def evaluate(dataset_path: Path, *, show_failures: bool = True) -> int:
    if not dataset_path.exists():
        print(f"Dataset not found: {dataset_path}")
        print("Place sample_conversations.jsonl in data/ and re-run scripts/eval_samples.py.")
        return 1

    per_action: dict[str, list[bool]] = defaultdict(list)
    per_lang: dict[str, list[bool]] = defaultdict(list)
    failures: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "eval.db"
        db.init_db(db_path)

        with dataset_path.open("r", encoding="utf-8") as handle:
            for idx, raw in enumerate(handle, start=1):
                raw = raw.strip()
                if not raw:
                    continue
                record = json.loads(raw)
                gold = record.get("gold") if isinstance(record.get("gold"), dict) else {"action": record.get("outcome", "")}
                action = str(gold.get("action") or "")
                lang = str(record.get("language") or "en")
                reason_code = str(record.get("reason_code") or "CUSTOMER_NOT_REACHABLE")
                awb = str(record.get("awb") or record.get("conversation_id") or f"EVAL{idx:04d}")
                ndr = {
                    "awb": awb,
                    "brand": str(record.get("brand") or "TestBrand"),
                    "reason_code": reason_code,
                    "cod_amount": int(record.get("cod_amount") or 500),
                    "customer": {
                        "name": "Customer",
                        "phone": "9000000000",
                        "preferred_language": None,
                    },
                    "address": {
                        "line1": "1 Test St",
                        "city": str(record.get("city") or "Bengaluru"),
                        "pincode": "560001",
                    },
                }

                fake_tms = FakeTmsClient()
                engine = ConversationEngine(
                    llm_classifier=lambda _: "unclear",
                    today_fn=lambda d=DEFAULT_TODAY: d,
                    db_path=db_path,
                )
                conv, openings = engine.start_conversation(ndr, tms_client=fake_tms)
                all_replies: list[str] = list(openings)
                forbidden_hit: str | None = None
                try:
                    for msg in openings:
                        assert_safe_outgoing(msg)
                except ForbiddenPromiseError as exc:
                    forbidden_hit = str(exc)

                turns = _extract_customer_turns(record)
                if action == "no_reply" and not turns:
                    all_replies.extend(engine.send_reminder(conv))
                    all_replies.extend(engine.send_reminder(conv))
                else:
                    for turn in turns:
                        replies = engine.handle(conv, turn, tms_client=fake_tms)
                        all_replies.extend(replies)
                        try:
                            for msg in replies:
                                assert_safe_outgoing(msg)
                        except ForbiddenPromiseError as exc:
                            forbidden_hit = str(exc)

                final_conv = db.get_conversation(conv["id"], db_path=db_path) or conv
                events = db.get_events(conversation_id=conv["id"], db_path=db_path)
                ok, detail = _check_outcome(
                    gold,
                    final_conv,
                    events,
                    fake_tms.writes,
                    fake_tms.checked_pincodes,
                    all_replies,
                    DEFAULT_TODAY,
                    forbidden_hit,
                )

                per_action[action].append(ok)
                per_lang[lang].append(ok)
                if not ok:
                    failures.append(
                        {
                            "id": awb,
                            "reason_code": reason_code,
                            "language": lang,
                            "turns": [mask_pii(t) for t in turns],
                            "gold": gold,
                            "actual": detail,
                        }
                    )

    total = sum(len(v) for v in per_action.values())
    passed = sum(sum(v) for v in per_action.values())
    overall_pct = (passed / total) * 100 if total else 0.0

    print("=== Engine Evaluation ===")
    print("Per action:")
    for action_name, results in sorted(per_action.items()):
        ok_count = sum(results)
        pct = (ok_count / len(results)) * 100 if results else 0.0
        print(f"  {action_name:18s}: {pct:6.2f}% ({ok_count}/{len(results)})")

    print("Per language:")
    for lang_name, results in sorted(per_lang.items()):
        ok_count = sum(results)
        pct = (ok_count / len(results)) * 100 if results else 0.0
        print(f"  {lang_name:18s}: {pct:6.2f}% ({ok_count}/{len(results)})")

    print(f"OVERALL             : {overall_pct:6.2f}% ({passed}/{total})")

    if show_failures and failures:
        print(f"\nFailures ({len(failures)}):")
        for f in failures:
            print(
                f"  [{f['id']}] reason={f['reason_code']} lang={f['language']} "
                f"turns={f['turns']!r} gold={f['gold']} actual={f['actual']}"
            )
    return 0 if overall_pct >= 95.0 else 1


if __name__ == "__main__":
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_DATASET
    raise SystemExit(evaluate(path))
