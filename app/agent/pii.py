"""PII masking helpers and logging filter for logs and outbound LLM prompts."""

from __future__ import annotations

import logging
import re

# Order matters: mask emails and phone numbers before broader address patterns
# so contact details are replaced with their most specific placeholder.
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")

# Covers +91/91-prefixed numbers (optionally spaced/hyphenated) and plain 10-digit
# numbers while leaving 6-digit Indian pincodes untouched.
_PHONE_RE = re.compile(
    r"(?<!\d)"
    r"(?:"
    r"(?:\+|00)?91[\s\-]?[6-9]\d{4}[\s\-]?\d{5}"
    r"|(?:\+|00)?91[\s\-]?[6-9]\d{2}[\s\-]\d{3}[\s\-]\d{4}"
    r"|[6-9]\d{4}[\s\-]\d{5}"
    r"|[6-9]\d{2}[\s\-]\d{3}[\s\-]\d{4}"
    r"|\d{10}"
    r")"
    r"(?!\d)"
)

# Labeled address lines (e.g. "Full address: ...", "New address - ...").
_LABELED_ADDRESS_RE = re.compile(
    r"\b(?:full|new|delivery|updated|correct)?\s*address(?:\s*is)?\s*[:\-]\s*[^\n]+",
    re.IGNORECASE,
)

# Structured Indian house/flat/unit/sector lines.
_UNIT_ADDRESS_RE = re.compile(
    r"\b(?:"
    r"flat|house|h\.?\s*no\.?|plot|door|d\.?\s*no\.?|shop|room|"
    r"bldg|building|block|sector|sec\.?|phase|ward|floor|flr|"
    r"apt\.?|apartment|society|soc\.?"
    r")\b[^\n]{2,}",
    re.IGNORECASE,
)

# Numbered street expressions (e.g. "12 MG Road, Indiranagar").
_STREET_ADDRESS_RE = re.compile(
    r"\b\d{1,5}[A-Za-z0-9/\-]*(?:,?\s+[A-Za-z0-9./\-]+){1,6}\s+"
    r"(?:road|rd|street|st|lane|ln|marg|gali|nagar|colony|layout|cross|main|avenue|ave|enclave|vihar|puram|chowk|bazaar)\b"
    r"[^\n]*",
    re.IGNORECASE,
)

# Comma-separated segment ending in a 6-digit pincode.
_PINCODE_ADDRESS_RE = re.compile(
    r"[^,\n]+,\s*[^,\n]+(?:,\s*[^\n]+)?\b\d{6}\b",
    re.IGNORECASE,
)


def mask_pii(text: str) -> str:
    """Replace phone numbers, emails, and address-like segments with placeholders."""
    if not text:
        return text

    masked = _EMAIL_RE.sub("[EMAIL]", text)
    masked = _PHONE_RE.sub("[PHONE]", masked)
    masked = _LABELED_ADDRESS_RE.sub("[ADDRESS]", masked)
    masked = _UNIT_ADDRESS_RE.sub("[ADDRESS]", masked)
    masked = _STREET_ADDRESS_RE.sub("[ADDRESS]", masked)
    masked = _PINCODE_ADDRESS_RE.sub("[ADDRESS]", masked)
    return masked


class PiiMaskingFilter(logging.Filter):
    """Logging filter that masks PII while preserving record.args shape.

    Uvicorn's AccessFormatter unpacks the 5-tuple ``record.args`` directly
    (client, method, path, http_version, status), so ``record.args`` must never
    be replaced with ``None``.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = mask_pii(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(
                mask_pii(item) if isinstance(item, str) else item
                for item in record.args
            )
        elif isinstance(record.args, dict):
            record.args = {
                key: mask_pii(value) if isinstance(value, str) else value
                for key, value in record.args.items()
            }
        return True
