"""Deterministic address extraction for line1, landmark, and pincode."""

from __future__ import annotations

import re
from typing import Any

# Strip general problem/intro clauses that frequently precede corrected addresses
# (e.g. "The address is wrong. It is ...", "House no is missing. Full address: ...",
# "Address galat hai.", "पता गलत है।", "முகவரி தவறு.").
_PROBLEM_LEAD_IN_RE = re.compile(
    r"^\s*(?:[^.!।:\n]*?\b(?:address|pata|house\s*no\.?|ghar\s+ka\s+(?:number|no\.?))\b"
    r"[^.!।:\n]*?\b(?:wrong|missing|galat|nahi|tha|hai)\b[^.!।:\n]*[.!।:\-]\s*)",
    re.IGNORECASE,
)
_INDIC_PROBLEM_LEAD_IN_RE = re.compile(
    r"^\s*(?:[^.!।:\n]*(?:पता|मकान|முகவரி)[^.!।:\n]*(?:गलत|नहीं|தவறு|இல்லை)[^.!।:\n]*[.!।:\-]\s*)",
    re.IGNORECASE,
)
_LEAD_IN_RE = re.compile(
    r"^\s*(?:"
    r"(?:sorry|actually|hi|hello|no|yes|ok|okay|please|pls|it\s+is|it's|this\s+is|here\s+is)\s*[,.\-:!]?\s*"
    r")*"
    r"(?:"
    r"(?:my\s+|the\s+)?(?:delivery\s+|new\s+|correct\s+|updated\s+|full\s+)?address\s+"
    r"(?:is\s+wrong|was\s+wrong|needs?\s+(?:to\s+be\s+)?update[d]?|is|should\s+be)\s*[:\-,.]?\s*"
    r"|(?:please\s+|kindly\s+)?(?:update|change|send|deliver)\s+(?:my\s+|the\s+)?(?:address|it|order)?\s*(?:to)?\s*[:\-,.]?\s*"
    r"|(?:full|new|delivery|updated|correct)\s+address\s*[:\-]\s*"
    r"|address\s*[:\-]\s*"
    r"|(?:mera\s+)?(?:naya\s+)?pata\s*(?:hai)?\s*[:\-]?\s*"
    r"|(?:मेरा\s+)?(?:नया\s+)?पता\s*(?:है)?\s*[:\-।]?\s*"
    r"|(?:புதிய\s+)?முகவரி\s*[:\-]?\s*"
    r")*"
    r"(?:it\s+is\s+|it's\s+|this\s+is\s+|here\s+is\s+)?",
    re.IGNORECASE,
)

_PINCODE_6_RE = re.compile(r"(?:pin(?:\s*code)?|पिन(?:\s*कोड)?|பின்கோடு)\s*[:\-]?\s*(\d{6})\b|\b(\d{6})\b", re.IGNORECASE)
_PINCODE_LABELED_BAD_RE = re.compile(
    r"(?:pin(?:\s*code)?|पिन(?:\s*कोड)?|பின்கோடு)\s*[:\-]?\s*(\d{1,5}|\d{7,})\b",
    re.IGNORECASE,
)
_PINCODE_5_RE = re.compile(r"\b(\d{5})\b")

# Landmark phrase AFTER marker: "near Apollo Hospital", "landmark: City Mall".
_LANDMARK_AFTER_RE = re.compile(
    r"(?:,\s*|;\s*|\s+|^)"
    r"(?:landmark\s*[:\-]?\s*|near\s+|opp(?:osite)?\.?\s+(?:to\s+)?|behind\s+|next\s+to\s+|beside\s+"
    r"|ke\s+paas\s+|ke\s+samne\s+|ke\s+saamne\s+|ke\s+peeche\s+|ke\s+piche\s+"
    r"|के\s*पास\s+|के\s*सामने\s+|लैंडमार्क\s*[:\-]?\s*"
    r"|அருகில்\s+|பக்கத்தில்\s+|எதிரில்\s+)"
    r"([^,;\n.]+)",
    re.IGNORECASE,
)

# Prefer comma/semicolon-separated clause before postposition so "12 MG Road, Metro ke paas"
# captures "Metro" rather than swallowing the street line.
_LANDMARK_BEFORE_COMMA_RE = re.compile(
    r"[,;]\s*([^,;\n]+?)\s+"
    r"(?:ke\s+paas|ke\s+samne|ke\s+saamne|ke\s+peeche|ke\s+piche|के\s*पास|के\s*सामने|அருகில்|பக்கத்தில்|எதிரில்)"
    r"(?=\s*[,;.\n]|$)",
    re.IGNORECASE,
)
_LANDMARK_BEFORE_RE = re.compile(
    r"(?:^|\s)([^,;\n]+?)\s+"
    r"(?:ke\s+paas|ke\s+samne|ke\s+saamne|ke\s+peeche|ke\s+piche|के\s*पास|के\s*सामने|அருகில்|பக்கத்தில்|எதிரில்)"
    r"(?=\s*[,;.\n]|$)",
    re.IGNORECASE,
)

_POSTPOSITION_ONLY_RE = re.compile(
    r"(?:^|\s)(?:ke\s+paas|ke\s+samne|ke\s+saamne|ke\s+peeche|ke\s+piche|के\s*पास|के\s*सामने|அருகில்|பக்கத்தில்|எதிரில்)\s*$",
    re.IGNORECASE,
)
_CLEAN_PUNCT_RE = re.compile(r"\s*,\s*,+\s*")
_MULTISPACE_RE = re.compile(r"\s+")
_TRAILING_PIN_LABEL_RE = re.compile(r"[,;\s]*(?:pin(?:\s*code)?|पिन(?:\s*कोड)?|பின்கோடு)\s*[:\-]?\s*$", re.IGNORECASE)


def _clean_segment(value: str) -> str | None:
    cleaned = _CLEAN_PUNCT_RE.sub(", ", value)
    cleaned = _TRAILING_PIN_LABEL_RE.sub("", cleaned)
    cleaned = _MULTISPACE_RE.sub(" ", cleaned).strip(" ,;:-.")
    return cleaned or None


def _extract_pincode(text: str) -> tuple[str | None, bool, str]:
    match6 = _PINCODE_6_RE.search(text)
    if match6:
        pincode = match6.group(1) or match6.group(2)
        remainder = text[: match6.start()] + " " + text[match6.end() :]
        return pincode, False, remainder

    bad_labeled = _PINCODE_LABELED_BAD_RE.search(text)
    if bad_labeled:
        remainder = text[: bad_labeled.start()] + " " + text[bad_labeled.end() :]
        return None, True, remainder

    match5 = _PINCODE_5_RE.search(text)
    if match5:
        remainder = text[: match5.start()] + " " + text[match5.end() :]
        return None, True, remainder

    return None, False, text


def _extract_landmark(text: str) -> tuple[str | None, str]:
    # Comma-delimited postposition form is the most unambiguous ("12 MG Rd, Metro ke paas").
    comma_before = _LANDMARK_BEFORE_COMMA_RE.search(text)
    if comma_before:
        candidate = comma_before.group(1).strip(" ,;:-.")
        if candidate:
            remainder = text[: comma_before.start()] + " " + text[comma_before.end() :]
            return _clean_segment(candidate), remainder

    after_match = _LANDMARK_AFTER_RE.search(text)
    if after_match:
        candidate = _POSTPOSITION_ONLY_RE.sub("", after_match.group(1)).strip(" ,;:-.")
        if candidate:
            remainder = text[: after_match.start()] + " " + text[after_match.end() :]
            return _clean_segment(candidate), remainder

    before_match = _LANDMARK_BEFORE_RE.search(text)
    if before_match:
        candidate = before_match.group(1).strip(" ,;:-.")
        if candidate:
            remainder = text[: before_match.start()] + " " + text[before_match.end() :]
            return _clean_segment(candidate), remainder

    return None, text


def parse_address(text: str) -> dict[str, Any]:
    """Parse free-text address into ``line1``, ``landmark``, ``pincode``, ``pincode_invalid``."""
    if not text or not text.strip():
        return {
            "line1": None,
            "landmark": None,
            "pincode": None,
            "pincode_invalid": False,
        }

    working = text.strip()
    # Apply problem-clause and lead-in stripping repeatedly for stacked intros
    # like "House no is missing. Full address: ...".
    for _ in range(3):
        stripped = _PROBLEM_LEAD_IN_RE.sub("", working)
        stripped = _INDIC_PROBLEM_LEAD_IN_RE.sub("", stripped)
        stripped = _LEAD_IN_RE.sub("", stripped)
        if stripped == working:
            break
        working = stripped

    pincode, pincode_invalid, working = _extract_pincode(working)
    landmark, working = _extract_landmark(working)
    line1 = _clean_segment(working)

    return {
        "line1": line1,
        "landmark": landmark,
        "pincode": pincode,
        "pincode_invalid": pincode_invalid,
    }
