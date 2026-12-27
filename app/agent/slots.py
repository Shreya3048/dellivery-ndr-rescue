"""Deterministic date and delivery slot parsing for IST scheduling."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
MAX_DAY_OFFSET = 3

_WEEKDAY_MAP: dict[str, int] = {
    "monday": 0,
    "mon": 0,
    "somwar": 0,
    "somvaar": 0,
    "सोमवार": 0,
    "திங்கள்": 0,
    "tuesday": 1,
    "tue": 1,
    "mangalwar": 1,
    "mangalvaar": 1,
    "मंगलवार": 1,
    "செவ்வாய்": 1,
    "wednesday": 2,
    "wed": 2,
    "budhwar": 2,
    "budhvaar": 2,
    "बुधवार": 2,
    "புதன்": 2,
    "thursday": 3,
    "thu": 3,
    "thur": 3,
    "guruwar": 3,
    "guruvaar": 3,
    "गुरुवार": 3,
    "வியாழன்": 3,
    "friday": 4,
    "fri": 4,
    "shukrawar": 4,
    "shukravaar": 4,
    "शुक्रवार": 4,
    "வெள்ளி": 4,
    "saturday": 5,
    "sat": 5,
    "shaniwar": 5,
    "shanivaar": 5,
    "शनिवार": 5,
    "சனி": 5,
    "sunday": 6,
    "sun": 6,
    "raviwar": 6,
    "ravivaar": 6,
    "रविवार": 6,
    "ஞாயிறு": 6,
}

# Order matters: check multi-word day-after phrases BEFORE single-word tomorrow.
_DAY_AFTER_PATTERNS = (
    re.compile(r"\bday\s+after\s+tomorrow\b", re.IGNORECASE),
    re.compile(r"\bday\s+after\b", re.IGNORECASE),
    re.compile(r"\bparson?\b", re.IGNORECASE),
    re.compile(r"परसों|परसो"),
    re.compile(r"நாளை\s*மறுநாள்"),
)
_TOMORROW_PATTERNS = (
    re.compile(r"\btomorrow\b", re.IGNORECASE),
    re.compile(r"\btmrw?\b", re.IGNORECASE),
    re.compile(r"\bkal\b", re.IGNORECASE),
    re.compile(r"कल"),
    re.compile(r"நாளை"),
)
_TODAY_PATTERNS = (
    re.compile(r"\btoday\b", re.IGNORECASE),
    re.compile(r"\baaj\b", re.IGNORECASE),
    re.compile(r"आज"),
    re.compile(r"இன்று"),
)
_IN_N_DAYS_RE = re.compile(r"\bin\s+(\d+)\s+days?\b|\b(\d+)\s+din\s+baad\b", re.IGNORECASE)
_ISO_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")

_SLOT_PATTERNS: tuple[tuple[str, tuple[re.Pattern[str], ...]], ...] = (
    (
        "morning",
        (
            re.compile(r"\b(?:morning|mrng|subah|subha|savere)\b", re.IGNORECASE),
            re.compile(r"सुबह|सवेरे"),
            re.compile(r"காலை"),
            re.compile(r"\b(?:8|9|10|11)\s*(?:am|a\.m\.)\b", re.IGNORECASE),
        ),
    ),
    (
        "afternoon",
        (
            re.compile(r"\b(?:afternoon|noon|midday|dopahar|dopaher)\b", re.IGNORECASE),
            re.compile(r"दोपहर"),
            re.compile(r"மதியம்"),
            re.compile(r"\b(?:12|1|2|3)\s*(?:pm|p\.m\.)\b", re.IGNORECASE),
        ),
    ),
    (
        "evening",
        (
            re.compile(r"\b(?:evening|eve|shaam|sham|raat|night)\b", re.IGNORECASE),
            re.compile(r"शाम|रात"),
            re.compile(r"மாலை|இரவு"),
            re.compile(r"\b(?:4|5|6|7|8)\s*(?:pm|p\.m\.)\b", re.IGNORECASE),
        ),
    ),
)


@dataclass(frozen=True)
class SlotResult:
    """Parsed delivery date and slot with constraint adjustment metadata.

    Unpacks cleanly as ``(date, slot)`` while also exposing ``moved_from_sunday``,
    ``clamped``, and ``note``.
    """

    date: date | None
    slot: str | None
    moved_from_sunday: bool = False
    clamped: bool = False
    original_date: date | None = None
    note: str | None = None

    def __iter__(self):
        yield self.date
        yield self.slot


def _match_any(text: str, patterns: tuple[re.Pattern[str], ...]) -> bool:
    return any(p.search(text) for p in patterns)


def _extract_raw_date(text: str, today_ist: date) -> date | None:
    iso_match = _ISO_DATE_RE.search(text)
    if iso_match:
        try:
            return date.fromisoformat(iso_match.group(1))
        except ValueError:
            pass

    if _match_any(text, _DAY_AFTER_PATTERNS):
        return today_ist + timedelta(days=2)
    if _match_any(text, _TOMORROW_PATTERNS):
        return today_ist + timedelta(days=1)
    if _match_any(text, _TODAY_PATTERNS):
        return today_ist

    n_days_match = _IN_N_DAYS_RE.search(text)
    if n_days_match:
        days = int(n_days_match.group(1) or n_days_match.group(2))
        return today_ist + timedelta(days=days)

    lowered = text.lower()
    for name, target_weekday in _WEEKDAY_MAP.items():
        # ASCII weekday names require word boundaries so "mon" does not match "money".
        if name.isascii():
            if not re.search(rf"\b{re.escape(name)}\b", lowered):
                continue
        elif name not in text:
            continue
        delta = (target_weekday - today_ist.weekday()) % 7
        return today_ist + timedelta(days=delta)

    return None


def _extract_slot(text: str) -> str | None:
    for slot_name, patterns in _SLOT_PATTERNS:
        if _match_any(text, patterns):
            return slot_name
    return None


def _enforce_window_and_no_sunday(
    raw_date: date,
    today_ist: date,
) -> tuple[date, bool, bool, str | None]:
    """Clamp to [today_ist, today_ist + 3] and shift off Sunday."""
    max_date = today_ist + timedelta(days=MAX_DAY_OFFSET)
    adjusted = raw_date
    clamped = False
    moved_from_sunday = False
    notes: list[str] = []

    if adjusted < today_ist:
        adjusted = today_ist
        clamped = True
        notes.append(f"Adjusted past date to {adjusted.isoformat()}")
    elif adjusted > max_date:
        adjusted = max_date
        clamped = True
        notes.append(f"Adjusted date to latest allowed day {adjusted.isoformat()}")

    if adjusted.weekday() == 6:  # Sunday
        moved_from_sunday = True
        next_day = adjusted + timedelta(days=1)
        if next_day <= max_date:
            adjusted = next_day
            notes.append(f"Moved from Sunday to Monday ({adjusted.isoformat()})")
        else:
            # Stepping to Monday would exceed +3 days, so use Saturday inside the window.
            adjusted = adjusted - timedelta(days=1)
            notes.append(f"Moved from Sunday to Saturday ({adjusted.isoformat()})")

    return adjusted, moved_from_sunday, clamped, "; ".join(notes) or None


def has_slot_signal(text: str, today_ist: date) -> bool:
    """Return True if text mentions any supported date or time-of-day cue."""
    return _extract_raw_date(text, today_ist) is not None or _extract_slot(text) is not None


def parse_slot(text: str, today_ist: date) -> SlotResult:
    """Parse a date and delivery slot from customer text in IST.

    Returns a ``SlotResult`` that unpacks to ``(date, slot)`` and reports when
    a Sunday or out-of-window date had to be moved.
    """
    if not text:
        return SlotResult(date=None, slot=None)

    raw_date = _extract_raw_date(text, today_ist)
    slot = _extract_slot(text)
    if raw_date is None:
        return SlotResult(date=None, slot=slot)

    adjusted, moved_from_sunday, clamped, note = _enforce_window_and_no_sunday(
        raw_date,
        today_ist,
    )
    return SlotResult(
        date=adjusted,
        slot=slot,
        moved_from_sunday=moved_from_sunday,
        clamped=clamped,
        original_date=raw_date,
        note=note,
    )
