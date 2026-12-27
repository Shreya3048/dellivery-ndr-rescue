"""Evaluation endpoints matching the exact external test contract.

Registered only when ``EVAL_ENABLED=true``. Uses placeholder engine hooks
until the hybrid rules + LLM conversation engine is implemented.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app import db

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/eval", tags=["eval"])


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


def _placeholder_start_engine(conversation: dict[str, Any]) -> list[str]:
    """Placeholder for starting an NDR conversation after fetching TMS context."""
    awb = conversation["awb"]
    return [
        f"Hello, this is Dellivery regarding shipment {awb}. "
        "Please tell us how you would like to proceed with your delivery."
    ]


def _placeholder_handle_message_engine(
    conversation: dict[str, Any],
    text: str,
) -> list[str]:
    """Placeholder for processing one customer turn synchronously."""
    _ = text  # Intentionally unused until the real engine is wired in.
    if conversation["opted_out"]:
        return []
    return [
        "Thank you for your reply. We have noted your request for shipment "
        f"{conversation['awb']}."
    ]


@router.post("/conversations", response_model=CreateEvalConversationResponse)
def start_eval_conversation(
    payload: CreateEvalConversationRequest,
) -> CreateEvalConversationResponse:
    """Create a conversation for an AWB and return the agent's opening messages."""
    conversation = db.create_conversation(
        awb=payload.awb,
        tms_api_key=payload.tms_api_key,
    )
    conv_id = conversation["id"]

    # Do not log payload.tms_api_key or any customer PII.
    db.add_event(
        awb=payload.awb,
        event_type="eval_conversation_started",
        detail="Conversation created via eval endpoint (placeholder engine).",
        conversation_id=conv_id,
    )
    logger.info("Started eval conversation id=%s awb=%s", conv_id, payload.awb)

    replies = _placeholder_start_engine(conversation)
    for reply in replies:
        db.add_message(conv_id, "agent", reply)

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
    """Deliver a customer message and return agent replies after processing."""
    conversation = db.get_conversation(conversation_id)
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found")

    db.add_message(conversation_id, "customer", payload.text)
    db.add_event(
        awb=conversation["awb"],
        event_type="customer_message_received",
        detail=f"Inbound message length={len(payload.text)}",
        conversation_id=conversation_id,
    )
    logger.info(
        "Processed eval message conversation_id=%s awb=%s",
        conversation_id,
        conversation["awb"],
    )

    replies = _placeholder_handle_message_engine(conversation, payload.text)
    for reply in replies:
        db.add_message(conversation_id, "agent", reply)

    return SendEvalMessageResponse(
        messages=[EvalMessage(text=reply) for reply in replies],
    )
