"""Evaluation endpoints matching the exact external test contract.

Registered only when ``EVAL_ENABLED=true`` and wired to ConversationEngine.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app import db
from app.agent.engine import ConversationEngine
from app.tms.client import TmsClient, TmsError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/eval", tags=["eval"])

_ENGINE = ConversationEngine()


def get_engine() -> ConversationEngine:
    """Return the shared ConversationEngine instance (overrideable in tests)."""
    return _ENGINE


class CreateEvalConversationRequest(BaseModel):
    awb: str
    tms_api_key: str


class SendEvalMessageRequest(BaseModel):
    text: str


class EvalMessage(BaseModel):
    text: str


class CreateEvalConversationResponse(BaseModel):
    conversation_id: str
    messages: list[EvalMessage]


class SendEvalMessageResponse(BaseModel):
    messages: list[EvalMessage]


@router.post("/conversations", response_model=CreateEvalConversationResponse)
def start_eval_conversation(
    payload: CreateEvalConversationRequest,
) -> CreateEvalConversationResponse:
    """Fetch the shipment's NDR from TMS, start the conversation, and return openings."""
    try:
        with TmsClient(payload.tms_api_key) as client:
            ndr = client.get_ndr(payload.awb)
    except TmsError as exc:
        status = exc.status_code if exc.status_code in {401, 403, 404} else 502
        logger.warning("Failed to fetch NDR awb=%s status=%s", payload.awb, exc.status_code)
        raise HTTPException(status_code=status, detail=str(exc)) from exc

    if ndr is None:
        raise HTTPException(status_code=404, detail=f"No NDR found for AWB {payload.awb}")

    engine = get_engine()
    conversation, replies = engine.start_conversation(
        ndr,
        tms_api_key=payload.tms_api_key,
    )
    conv_id = conversation["id"]
    # Never log payload.tms_api_key or customer PII.
    logger.info("Started eval conversation id=%s awb=%s", conv_id, payload.awb)

    return CreateEvalConversationResponse(
        conversation_id=conv_id,
        messages=[EvalMessage(text=reply) for reply in replies],
    )


@router.post(
    "/conversations/{conversation_id}/messages",
    response_model=SendEvalMessageResponse,
)
def send_eval_message(
    conversation_id: str,
    payload: SendEvalMessageRequest,
) -> SendEvalMessageResponse:
    """Deliver a customer message and return replies only after TMS write-back completes."""
    conversation = db.get_conversation(conversation_id)
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found")

    engine = get_engine()
    replies = engine.handle(conversation, payload.text)
    logger.info(
        "Processed eval message conversation_id=%s awb=%s",
        conversation_id,
        conversation["awb"],
    )

    return SendEvalMessageResponse(
        messages=[EvalMessage(text=reply) for reply in replies],
    )
