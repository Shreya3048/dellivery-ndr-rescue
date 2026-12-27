"""Gemini REST fallback intent classifier (temperature 0, strict JSON, PII-masked)."""

from __future__ import annotations

import json
import logging

import httpx

from app.agent.intents import INTENTS
from app.agent.pii import mask_pii
from app.config import get_settings

logger = logging.getLogger(__name__)

_ALLOWED_INTENTS = frozenset(INTENTS)
_DEFAULT_TIMEOUT_SECONDS = 5.0
_GEMINI_URL_TEMPLATE = (
    "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
)

_SYSTEM_INSTRUCTION = (
    "You are an intent classifier for a failed courier delivery chat. "
    "Classify the customer message into EXACTLY ONE intent from this list: "
    f"{', '.join(INTENTS)}. "
    'Respond with strict JSON only: {"intent": "<label>"}. '
    "If unsure, return {\"intent\": \"unclear\"}."
)


def _extract_intent(payload: object) -> str:
    if not isinstance(payload, dict):
        return "unclear"
    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return "unclear"
    content = candidates[0].get("content") if isinstance(candidates[0], dict) else None
    parts = content.get("parts") if isinstance(content, dict) else None
    if not isinstance(parts, list) or not parts or not isinstance(parts[0], dict):
        return "unclear"
    raw_text = parts[0].get("text")
    if not isinstance(raw_text, str):
        return "unclear"

    parsed = json.loads(raw_text)
    if not isinstance(parsed, dict):
        return "unclear"
    intent = parsed.get("intent")
    if isinstance(intent, str) and intent in _ALLOWED_INTENTS:
        return intent
    return "unclear"


def classify_with_llm(
    text: str,
    *,
    api_key: str | None = None,
    model: str | None = None,
    timeout: float = _DEFAULT_TIMEOUT_SECONDS,
    transport: httpx.BaseTransport | None = None,
) -> str:
    """Classify a PII-masked message via Gemini REST; return ``unclear`` on any failure."""
    cfg = get_settings()
    resolved_key = (api_key if api_key is not None else cfg.gemini_api_key).strip()
    resolved_model = (model if model is not None else cfg.gemini_model).strip()
    if not resolved_key or not resolved_model or not text or not text.strip():
        return "unclear"

    # Always mask PII before sending any text to an external LLM API.
    masked_text = mask_pii(text)
    url = _GEMINI_URL_TEMPLATE.format(model=resolved_model)
    body = {
        "systemInstruction": {"parts": [{"text": _SYSTEM_INSTRUCTION}]},
        "contents": [{"role": "user", "parts": [{"text": masked_text}]}],
        "generationConfig": {
            "temperature": 0,
            "responseMimeType": "application/json",
        },
    }

    try:
        with httpx.Client(timeout=timeout, transport=transport) as client:
            # Send the API key in a header instead of query params to avoid URL leaks.
            response = client.post(
                url,
                headers={"x-goog-api-key": resolved_key},
                json=body,
            )
        if response.status_code != 200:
            logger.warning("Gemini classifier returned HTTP %d", response.status_code)
            return "unclear"
        return _extract_intent(response.json())
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        logger.warning("Gemini classifier fallback failed: %s", type(exc).__name__)
        return "unclear"
