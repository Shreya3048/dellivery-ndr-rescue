"""Replay data/sample_conversations.jsonl through agent parsers and report accuracy."""

from __future__ import annotations

import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

# Allow running directly as `python scripts/eval_parsers.py`.
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.agent.address import parse_address
from app.agent.intents import classify
from app.agent.language import detect_language
from app.agent.slots import IST, parse_slot

DEFAULT_DATASET = ROOT / "data" / "sample_conversations.jsonl"


def _norm(value: Any) -> str:
    return " ".join(str(value or "").strip().lower().split())


def _pct(correct: int, total: int) -> str:
    if total == 0:
        return "n/a (0/0)"
    return f"{(correct / total) * 100:.2f}% ({correct}/{total})"


def _iter_customer_turns(record: dict[str, Any]) -> list[str]:
    turns = record.get("messages") or record.get("turns") or record.get("conversation") or []
    result: list[str] = []
    for turn in turns:
        if not isinstance(turn, dict):
            continue
        role = str(turn.get("role") or turn.get("sender") or "").lower()
        if role in {"customer", "user"}:
            text = str(turn.get("text") or turn.get("content") or "")
            if text:
                result.append(text)
    return result


def evaluate(dataset_path: Path) -> int:
    if not dataset_path.exists():
        print(f"Dataset not found: {dataset_path}")
        print("Place sample_conversations.jsonl in data/ and re-run scripts/eval_parsers.py.")
        return 1

    today_ist = datetime.now(IST).date()

    lang_ok = lang_total = 0
    intent_ok = intent_total = 0
    slot_ok = slot_total = 0
    addr_ok = addr_total = 0
    lang_misses: list[tuple[str, str, str]] = []
    addr_misses: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    slot_misses: list[tuple[str, Any, Any]] = []

    with dataset_path.open("r", encoding="utf-8") as handle:
        for line_no, raw in enumerate(handle, start=1):
            raw = raw.strip()
            if not raw:
                continue
            record = json.loads(raw)
            turns = _iter_customer_turns(record)
            gold_lang = record.get("language") or record.get("lang")
            gold_outcome = record.get("outcome") or record.get("expected_outcome")
            gold_slot = record.get("slot") or record.get("expected_slot")
            gold_addr = record.get("address") or record.get("expected_address")
            base_date_raw = record.get("today") or record.get("base_date")
            ref_today = date.fromisoformat(base_date_raw) if isinstance(base_date_raw, str) else today_ist

            # Language detection: evaluate on the first substantive customer turn.
            if gold_lang and turns:
                first_turn = next(
                    (t for t in turns if t.strip().upper() not in {"STOP", "OK", "YES", "NO"}),
                    turns[0],
                )
                pred_lang = detect_language(first_turn)
                lang_total += 1
                if _norm(pred_lang) == _norm(gold_lang):
                    lang_ok += 1
                else:
                    lang_misses.append((str(gold_lang), pred_lang, first_turn))

            # Intent classification: check if any turn matches expected outcome signal.
            outcome_to_intent = {
                "opt_out": "stop",
                "close_politely": "abuse",
                "no_promise": "asks_discount",
                "rto": "refuse_rto",
                "prepaid": "wants_prepaid",
                "reattempt": "provides_slot",
                "address_update": "provides_address",
                "redirect": "offtopic",
            }
            if gold_outcome in outcome_to_intent and turns:
                target_intent = outcome_to_intent[gold_outcome]
                preds = [classify(t, str(gold_lang or "en"), today_ist=ref_today) for t in turns]
                intent_total += 1
                if target_intent in preds:
                    intent_ok += 1

            # Slot parsing: check best matching turn if gold slot/day_offset is provided.
            if isinstance(gold_slot, dict) or gold_outcome == "reattempt":
                expected_slot_name = (
                    gold_slot.get("slot") if isinstance(gold_slot, dict) else record.get("slot_name")
                )
                expected_offset = (
                    gold_slot.get("day_offset") if isinstance(gold_slot, dict) else record.get("day_offset")
                )
                if expected_slot_name is not None or expected_offset is not None:
                    slot_total += 1
                    parsed_slots = [parse_slot(t, ref_today) for t in turns]
                    expected_date = (
                        ref_today + timedelta(days=int(expected_offset))
                        if expected_offset is not None
                        else None
                    )
                    matched = any(
                        (expected_slot_name is None or p.slot == expected_slot_name)
                        and (
                            expected_date is None
                            or p.date == expected_date
                            or (p.moved_from_sunday and expected_date.weekday() == 6)
                        )
                        for p in parsed_slots
                    )
                    if matched:
                        slot_ok += 1
                    else:
                        slot_misses.append((f"offset={expected_offset} slot={expected_slot_name}", parsed_slots, turns))

            # Address parsing: match line1, landmark, pincode fields.
            if isinstance(gold_addr, dict):
                addr_total += 1
                parsed_addrs = [parse_address(t) for t in turns]
                best = max(
                    parsed_addrs,
                    key=lambda a: sum(
                        1
                        for k in ("line1", "landmark", "pincode")
                        if gold_addr.get(k) and _norm(a.get(k)) == _norm(gold_addr.get(k))
                    ),
                    default={"line1": None, "landmark": None, "pincode": None},
                )
                matched = all(
                    gold_addr.get(k) is None or _norm(best.get(k)) == _norm(gold_addr.get(k))
                    for k in ("line1", "landmark", "pincode")
                )
                if matched:
                    addr_ok += 1
                else:
                    addr_misses.append((f"line {line_no}", gold_addr, best))

    print("=== Parser Evaluation ===")
    print(f"language: {_pct(lang_ok, lang_total)}")
    print(f"intent:   {_pct(intent_ok, intent_total)}")
    print(f"slot:     {_pct(slot_ok, slot_total)}")
    print(f"address:  {_pct(addr_ok, addr_total)}")

    if lang_misses:
        print("\nLanguage misses (first 10):")
        for gold, pred, text in lang_misses[:10]:
            print(f"  gold={gold} pred={pred} text={text!r}")
    if slot_misses:
        print("\nSlot misses (first 10):")
        for expected, preds, _ in slot_misses[:10]:
            print(f"  expected=({expected}) got={[(str(p.date), p.slot) for p in preds]}")
    if addr_misses:
        print("\nAddress misses (first 10):")
        for label, gold, pred in addr_misses[:10]:
            print(f"  {label}: gold={gold} pred={pred}")
    return 0


if __name__ == "__main__":
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_DATASET
    raise SystemExit(evaluate(path))
