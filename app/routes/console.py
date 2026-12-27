"""Ops console and customer chat JSON API routes under /api/console."""

from __future__ import annotations

import logging
import statistics
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from app import db
from app.agent.engine import STATE_DONE, ConversationEngine
from app.agent.templates import ForbiddenPromiseError, assert_safe_outgoing
from app.config import get_settings
from app.poller import poll_once
from app.tms.client import TmsClient, TmsError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/console", tags=["console"])

RESCUED_OUTCOMES = frozenset({"reattempt", "address_update", "prepaid"})
# Rough blended estimate per small Gemini Flash JSON classification call.
EST_COST_PER_LLM_CALL_USD = 0.0002

_ENGINE = ConversationEngine()


def get_engine() -> ConversationEngine:
    """Return the shared ConversationEngine instance (overrideable in tests)."""
    return _ENGINE


def _sanitize_conversation(conv: dict[str, Any]) -> dict[str, Any]:
    """Strip secrets (tms_api_key) before returning conversation records to UI."""
    return {k: v for k, v in conv.items() if k != "tms_api_key"}


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


class HumanMessageRequest(BaseModel):
    text: str


class StartChatRequest(BaseModel):
    awb: str


class ChatMessageRequest(BaseModel):
    text: str


@router.get("/conversations")
def list_conversations(
    status: str | None = Query(default=None),
    reason_code: str | None = Query(default=None),
    brand: str | None = Query(default=None),
    language: str | None = Query(default=None),
) -> list[dict[str, Any]]:
    """List conversations with optional filtering by status, reason, brand, language."""
    rows = db.list_conversations(status=status or None)
    result: list[dict[str, Any]] = []
    for row in rows:
        if reason_code and (row.get("reason_code") or "").lower() != reason_code.lower():
            continue
        if brand and (row.get("brand") or "").lower() != brand.lower():
            continue
        if language and (row.get("language") or "").lower() != language.lower():
            continue
        result.append(_sanitize_conversation(row))
    return result


@router.get("/conversations/{conversation_id}")
def get_conversation_detail(conversation_id: str) -> dict[str, Any]:
    """Return conversation metadata, messages, and shipment event timeline."""
    conv = db.get_conversation(conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return {
        "conversation": _sanitize_conversation(conv),
        "messages": db.get_messages(conversation_id),
        "timeline": db.get_events(awb=conv["awb"]),
    }


@router.post("/conversations/{conversation_id}/takeover")
def takeover_conversation(conversation_id: str) -> dict[str, Any]:
    """Assign conversation to a human ops agent and pause auto-replies."""
    conv = db.get_conversation(conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    updated = db.update_conversation(conversation_id, takeover=1) or conv
    db.add_event(
        conv["awb"],
        "human_takeover",
        detail="Ops agent took over conversation",
        conversation_id=conversation_id,
    )
    return {"conversation": _sanitize_conversation(updated)}


@router.post("/conversations/{conversation_id}/human-message")
def send_human_message(
    conversation_id: str,
    payload: HumanMessageRequest,
) -> dict[str, Any]:
    """Send a manual message from an ops agent (blocked for opted-out or forbidden terms)."""
    conv = db.get_conversation(conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if conv["opted_out"]:
        raise HTTPException(status_code=409, detail="Customer has opted out; cannot send messages")

    text = payload.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Message text cannot be empty")
    try:
        assert_safe_outgoing(text)
    except ForbiddenPromiseError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    msg = db.add_message(conversation_id, "human", text)
    db.add_event(
        conv["awb"],
        "human_message_sent",
        detail=f"length={len(text)}",
        conversation_id=conversation_id,
    )
    return {"message": msg}


@router.post("/conversations/{conversation_id}/release")
def release_conversation(conversation_id: str) -> dict[str, Any]:
    """Release human takeover so automated replies can resume."""
    conv = db.get_conversation(conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    updated = db.update_conversation(conversation_id, takeover=0) or conv
    db.add_event(
        conv["awb"],
        "human_released",
        detail="Ops agent released conversation back to AI agent",
        conversation_id=conversation_id,
    )
    return {"conversation": _sanitize_conversation(updated)}


@router.get("/shipments/{awb}/timeline")
def get_shipment_timeline(awb: str) -> dict[str, Any]:
    """Return the event timeline for a shipment AWB."""
    return {"awb": awb, "timeline": db.get_events(awb=awb)}


@router.post("/ingest")
def trigger_ingest(limit: int = Query(default=25, ge=1, le=200)) -> dict[str, int]:
    """Run one NDR poll immediately using the configured TMS API key."""
    cfg = get_settings()
    if not cfg.tms_api_key:
        raise HTTPException(status_code=400, detail="TMS_API_KEY is not configured")
    return poll_once(engine=get_engine(), max_new=limit)


@router.get("/metrics")
def get_metrics() -> dict[str, Any]:
    """Return summary operational metrics and LLM cost-per-rescued estimate."""
    conversations = db.list_conversations()
    contacted = len(conversations)
    resolved = 0
    rescued = 0
    resolve_durations: list[float] = []

    for conv in conversations:
        is_resolved = conv.get("status") == "resolved" or conv.get("state") == STATE_DONE
        if is_resolved:
            resolved += 1
            created = _parse_iso(conv.get("created_at"))
            done_at = _parse_iso(conv.get("resolved_at"))
            if created is not None and done_at is not None:
                resolve_durations.append(max(0.0, (done_at - created).total_seconds()))
        if conv.get("outcome") in RESCUED_OUTCOMES:
            rescued += 1

    rescued_pct = round((rescued / contacted) * 100, 1) if contacted > 0 else 0.0
    median_seconds = (
        round(statistics.median(resolve_durations), 1) if resolve_durations else None
    )

    events = db.get_events()
    llm_calls = sum(
        1
        for evt in events
        if evt.get("type") == "intent_classified" and "source=llm" in str(evt.get("detail") or "")
    )
    est_cost_usd = round(llm_calls * EST_COST_PER_LLM_CALL_USD, 6)
    cost_per_rescued = round(est_cost_usd / rescued, 6) if rescued > 0 else None

    return {
        "contacted": contacted,
        "resolved": resolved,
        "rescued": rescued,
        "rescued_pct": rescued_pct,
        "median_time_to_resolve_seconds": median_seconds,
        "llm_calls": llm_calls,
        "estimated_llm_cost_usd": est_cost_usd,
        "cost_per_rescued_usd": cost_per_rescued,
    }


@router.post("/chat/conversations")
def start_chat_conversation(payload: StartChatRequest) -> dict[str, Any]:
    """Start or resume a customer chat session for an AWB using the shared engine."""
    awb = payload.awb.strip()
    if not awb:
        raise HTTPException(status_code=400, detail="AWB is required")

    existing = db.get_conversation_by_awb(awb)
    if existing is not None:
        return {
            "conversation": _sanitize_conversation(existing),
            "messages": db.get_messages(existing["id"]),
        }

    cfg = get_settings()
    if not cfg.tms_api_key:
        raise HTTPException(status_code=400, detail="TMS_API_KEY is not configured")

    try:
        with TmsClient(cfg.tms_api_key) as client:
            ndr = client.get_ndr(awb)
    except TmsError as exc:
        status = exc.status_code if exc.status_code in {401, 403, 404} else 502
        raise HTTPException(status_code=status, detail=str(exc)) from exc

    if ndr is None:
        raise HTTPException(status_code=404, detail=f"No NDR found for AWB {awb}")

    conv, _ = get_engine().start_conversation(ndr, tms_api_key=cfg.tms_api_key)
    return {
        "conversation": _sanitize_conversation(conv),
        "messages": db.get_messages(conv["id"]),
    }


@router.post("/chat/conversations/{conversation_id}/messages")
def send_chat_message(
    conversation_id: str,
    payload: ChatMessageRequest,
) -> dict[str, Any]:
    """Process one customer message in the WhatsApp-style chat UI."""
    conv = db.get_conversation(conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")

    replies = get_engine().handle(conv, payload.text)
    updated = db.get_conversation(conversation_id) or conv
    return {
        "replies": [{"text": r} for r in replies],
        "conversation": _sanitize_conversation(updated),
        "messages": db.get_messages(conversation_id),
    }
