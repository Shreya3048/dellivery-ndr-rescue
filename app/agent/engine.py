"""Hybrid rules + LLM-fallback conversation engine for NDR resolution."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from app import db
from app.agent.address import parse_address
from app.agent.intents import classify
from app.agent.language import detect_language
from app.agent.llm import classify_with_llm
from app.agent.pii import mask_pii
from app.agent.slots import IST, parse_slot
from app.agent.templates import (
    SUPPORTED_LANGUAGES,
    assert_safe_outgoing,
    opening_key_for_reason,
    render,
)
from app.config import get_settings
from app.tms.client import TmsClient, TmsError

logger = logging.getLogger(__name__)

# Explicit conversation states.
STATE_OPENED = "OPENED"
STATE_COLLECTING = "COLLECTING"
STATE_CONFIRMING = "CONFIRMING"
STATE_DONE = "DONE"
STATE_CLOSED = "CLOSED"
STATE_HANDOFF = "HANDOFF"

# Short language-neutral replies that should preserve the established language.
_NEUTRAL_TOKENS = frozenset({"stop", "ok", "okay", "yes", "no", "yup", "yep", "nah", "nope"})


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _should_keep_language(text: str, detected: str, current: str | None) -> bool:
    if not current or current not in SUPPORTED_LANGUAGES or current == "en":
        return False
    if detected != "en":
        return False
    stripped = text.strip().lower().strip(".,!?")
    # Preserve hi/ta/hinglish when the customer sends only digits (pincode) or "ok"/"yes"/"STOP".
    return stripped.isdigit() or stripped in _NEUTRAL_TOKENS


def _default_flow(reason_code: str | None) -> str:
    code = (reason_code or "").upper()
    if code == "ADDRESS_ISSUE":
        return "address_update"
    if code == "COD_NOT_READY":
        return "prepaid_or_reattempt"
    if code == "CUSTOMER_REFUSED":
        return "rto_or_reattempt"
    return "reattempt"


def _write_succeeded(result: Any) -> bool:
    if isinstance(result, dict):
        return bool(result.get("ok", False))
    return bool(getattr(result, "ok", False))


def _write_reconciled(result: Any) -> bool:
    if isinstance(result, dict):
        return bool(result.get("reconciled", False))
    return bool(getattr(result, "reconciled", False))


class ConversationEngine:
    """Controls NDR conversation state, safety invariants, and all TMS writes."""

    def __init__(
        self,
        *,
        tms_client_factory: Callable[[str], Any] | None = None,
        llm_classifier: Callable[[str], str] | None = None,
        today_fn: Callable[[], date] | None = None,
        db_path: str | Path | None = None,
        ops_contact: str | None = None,
    ) -> None:
        self._tms_client_factory = tms_client_factory or (lambda key: TmsClient(key))
        self._llm_classifier = llm_classifier or classify_with_llm
        self._today_fn = today_fn or (lambda: datetime.now(IST).date())
        self._db_path = db_path
        self._ops_contact_override = ops_contact
        self._clients_by_conv: dict[str, Any] = {}
        self.last_conversation: dict[str, Any] | None = None

    @property
    def _ops_contact(self) -> str:
        return self._ops_contact_override or get_settings().ops_contact

    def _get_client(self, conversation: dict[str, Any], explicit_client: Any = None) -> tuple[Any, bool]:
        """Return ``(client, should_close)`` using explicit, cached, or factory client."""
        if explicit_client is not None:
            return explicit_client, False
        conv_id = conversation["id"]
        if conv_id in self._clients_by_conv:
            return self._clients_by_conv[conv_id], False
        api_key = conversation.get("tms_api_key") or get_settings().tms_api_key
        if not api_key:
            raise TmsError("No TMS API key available for conversation")
        return self._tms_client_factory(api_key), True

    def _emit_replies(self, conversation_id: str, replies: list[str]) -> list[str]:
        safe_replies = [assert_safe_outgoing(r) for r in replies]
        for msg in safe_replies:
            db.add_message(conversation_id, "agent", msg, db_path=self._db_path)
        return safe_replies

    def _event(
        self,
        awb: str,
        conversation_id: str,
        event_type: str,
        detail: str | None = None,
    ) -> None:
        db.add_event(
            awb,
            event_type,
            detail=detail,
            conversation_id=conversation_id,
            db_path=self._db_path,
        )

    def start_conversation(
        self,
        ndr: dict[str, Any],
        tms_client: Any = None,
        *,
        tms_api_key: str | None = None,
    ) -> tuple[dict[str, Any], list[str]]:
        """Create a DB conversation for an NDR and return ``(conversation, openings)``."""
        awb = str(ndr["awb"])
        brand = str(ndr.get("brand") or "Dellivery")
        reason_code = str(ndr.get("reason_code") or "")
        customer = ndr.get("customer") if isinstance(ndr.get("customer"), dict) else {}
        address = ndr.get("address") if isinstance(ndr.get("address"), dict) else {}
        pref_lang = customer.get("preferred_language")
        language = pref_lang if pref_lang in SUPPORTED_LANGUAGES else "en"
        cod_amount = ndr.get("cod_amount") or 0

        conversation = db.create_conversation(
            awb=awb,
            brand=brand,
            reason_code=reason_code,
            language=language,
            state=STATE_OPENED,
            status="open",
            customer_name=customer.get("name"),
            tms_api_key=tms_api_key,
            db_path=self._db_path,
        )
        conv_id = conversation["id"]
        if tms_client is not None:
            self._clients_by_conv[conv_id] = tms_client

        context: dict[str, Any] = {
            "brand": brand,
            "cod_amount": cod_amount,
            "city": address.get("city") or "",
            "expected_flow": _default_flow(reason_code),
            "pending_action": None,
            "reattempt_booked": False,
            "write_completed": False,
            "date_draft": None,
            "slot_draft": None,
            "line1_draft": None,
            "landmark_draft": None,
            "pincode_draft": None,
        }
        db.set_context(conv_id, context, db_path=self._db_path)
        self._event(
            awb,
            conv_id,
            "conversation_started",
            detail=f"reason_code={reason_code} language={language}",
        )

        opening = render(
            opening_key_for_reason(reason_code),
            language,
            brand=brand,
            awb=awb,
            cod_amount=cod_amount,
        )
        replies = self._emit_replies(conv_id, [opening])
        self.last_conversation = conversation
        return conversation, replies

    def start(self, ndr: dict[str, Any], tms_client: Any = None) -> list[str]:
        """Start an NDR conversation and return the opening message list."""
        _, replies = self.start_conversation(ndr, tms_client=tms_client)
        return replies

    def send_reminder(self, conversation: dict[str, Any]) -> list[str]:
        """Send at most one reminder to a silent customer; otherwise hand off to ops."""
        conv = db.get_conversation(conversation["id"], db_path=self._db_path)
        if conv is None or conv["opted_out"] or conv["state"] in {STATE_DONE, STATE_CLOSED, STATE_HANDOFF}:
            return []
        if conv["reminder_sent"]:
            db.update_conversation(
                conv["id"],
                state=STATE_HANDOFF,
                status="handoff",
                outcome="no_reply",
                takeover=1,
                db_path=self._db_path,
            )
            self._event(conv["awb"], conv["id"], "no_reply_handoff", "Handed to ops after single reminder")
            return []

        lang = conv.get("language") or "en"
        msg = render("reminder", lang, awb=conv["awb"])
        db.update_conversation(conv["id"], reminder_sent=1, db_path=self._db_path)
        self._event(conv["awb"], conv["id"], "reminder_sent", "Single reminder sent")
        return self._emit_replies(conv["id"], [msg])

    def _classify_hybrid(self, text: str, language: str, today: date) -> tuple[str, str]:
        intent = classify(text, language, today_ist=today)
        if intent != "unclear":
            return intent, "rules"
        llm_intent = self._llm_classifier(text)
        return llm_intent, "llm"

    def _handle_stop(
        self,
        conv: dict[str, Any],
        lang: str,
        tms_client: Any,
    ) -> list[str]:
        conv_id = conv["id"]
        awb = conv["awb"]
        client, should_close = self._get_client(conv, tms_client)
        ok = False
        err_status: int | None = None
        err_body = ""
        err_msg = ""
        try:
            res = client.opt_out(awb)
            ok = _write_succeeded(res)
            if not ok:
                err_msg = str(getattr(res, "error", None) or "write returned ok=False")
        except Exception as exc:  # noqa: BLE001 - safety rule: opt out locally even if TMS fails
            err_status = getattr(exc, "status_code", None)
            err_body = str(getattr(exc, "body", None) or "")
            err_msg = str(exc)
        finally:
            if should_close and hasattr(client, "close"):
                client.close()

        # Set opted_out=1 unconditionally so no subsequent message is ever sent.
        if ok:
            db.update_conversation(
                conv_id,
                opted_out=1,
                state=STATE_CLOSED,
                status="closed",
                outcome="opt_out",
                resolved_at=_utc_now(),
                db_path=self._db_path,
            )
            self._event(awb, conv_id, "opt_out_done", "TMS opt-out recorded")
            return self._emit_replies(conv_id, [render("optout_confirm", lang)])

        masked_body = mask_pii(err_body[:400]) if err_body else ""
        masked_err = mask_pii(err_msg[:300]) if err_msg else ""
        logger.warning(
            "TMS opt_out failed awb=%s status=%s body=%s error=%s",
            awb,
            err_status,
            masked_body,
            masked_err,
        )
        db.update_conversation(
            conv_id,
            opted_out=1,
            state=STATE_HANDOFF,
            status="handoff",
            outcome="opt_out",
            takeover=1,
            db_path=self._db_path,
        )
        self._event(
            awb,
            conv_id,
            "tms_write_failed",
            f"action=opt_out status={err_status} body={masked_body or masked_err}",
        )
        return self._emit_replies(
            conv_id,
            [render("handoff", lang, ops_contact=self._ops_contact)],
        )

    def _execute_pending_write(
        self,
        conv: dict[str, Any],
        ctx: dict[str, Any],
        lang: str,
        tms_client: Any,
    ) -> list[str]:
        conv_id = conv["id"]
        awb = conv["awb"]
        pending = ctx.get("pending_action")
        if not isinstance(pending, dict):
            return self._emit_replies(conv_id, [render("clarify", lang)])

        # Strict idempotency guard: never write twice after DONE.
        if conv["state"] == STATE_DONE or ctx.get("write_completed"):
            return self._emit_replies(
                conv_id,
                [render("already_done", lang, awb=awb, ops_contact=self._ops_contact)],
            )

        action = pending["type"]
        if action == "reattempt" and ctx.get("reattempt_booked"):
            return self._emit_replies(
                conv_id,
                [render("already_done", lang, awb=awb, ops_contact=self._ops_contact)],
            )

        err_status: int | None = None
        err_body = ""
        err_msg = ""
        client, should_close = self._get_client(conv, tms_client)
        try:
            if action == "reattempt":
                result = client.reattempt(
                    awb,
                    pending["date"],
                    pending["slot"],
                    note=pending.get("note", ""),
                )
            elif action == "address_update":
                result = client.update_address(
                    awb,
                    pending["line1"],
                    pending.get("landmark", ""),
                    pending.get("city", ""),
                    pending["pincode"],
                )
            elif action == "prepaid":
                result = client.set_prepaid(awb)
            elif action == "rto":
                result = client.mark_rto(awb, pending.get("reason", "customer_refused"))
            else:
                raise ValueError(f"Unknown pending action: {action}")
        except Exception as exc:  # noqa: BLE001 - hand off cleanly rather than claiming success
            err_status = getattr(exc, "status_code", None)
            err_body = str(getattr(exc, "body", None) or "")
            err_msg = str(exc)
            result = None
        finally:
            if should_close and hasattr(client, "close"):
                client.close()

        if result is None or not _write_succeeded(result):
            if result is not None:
                res_err = result.get("error") if isinstance(result, dict) else getattr(result, "error", None)
                err_msg = str(res_err or "write returned ok=False")
            masked_body = mask_pii(err_body[:400]) if err_body else ""
            masked_err = mask_pii(err_msg[:300]) if err_msg else ""
            logger.warning(
                "TMS write failed awb=%s action=%s status=%s body=%s error=%s",
                awb,
                action,
                err_status,
                masked_body,
                masked_err,
            )
            db.update_conversation(
                conv_id,
                state=STATE_HANDOFF,
                status="handoff",
                outcome="handoff",
                takeover=1,
                db_path=self._db_path,
            )
            self._event(
                awb,
                conv_id,
                "tms_write_failed",
                f"action={action} status={err_status} body={masked_body or masked_err}",
            )
            return self._emit_replies(
                conv_id,
                [render("handoff", lang, ops_contact=self._ops_contact)],
            )

        ctx["write_completed"] = True
        ctx["pending_action"] = None
        if action == "reattempt":
            ctx["reattempt_booked"] = True
        db.set_context(conv_id, ctx, db_path=self._db_path)

        db.update_conversation(
            conv_id,
            state=STATE_DONE,
            status="resolved",
            outcome=action,
            resolved_at=_utc_now(),
            db_path=self._db_path,
        )
        reconciled = _write_reconciled(result)
        self._event(awb, conv_id, "tms_write_ok", f"action={action} reconciled={reconciled}")

        if action == "reattempt":
            msg = render("done_reattempt", lang, awb=awb, date=pending["date"], slot=pending["slot"])
        elif action == "address_update":
            msg = render("done_address", lang, awb=awb, line1=pending["line1"], pincode=pending["pincode"])
        elif action == "prepaid":
            msg = render("done_prepaid", lang, awb=awb)
        else:
            msg = render("done_rto", lang, awb=awb)
        return self._emit_replies(conv_id, [msg])

    def _confirm_slot(
        self,
        conv: dict[str, Any],
        ctx: dict[str, Any],
        lang: str,
        text: str,
        today: date,
    ) -> list[str]:
        conv_id = conv["id"]
        awb = conv["awb"]
        parsed = parse_slot(text, today)

        chosen_date = parsed.date.isoformat() if parsed.date else ctx.get("date_draft")
        chosen_slot = parsed.slot or ctx.get("slot_draft")
        note = parsed.note or ""

        ctx["date_draft"] = chosen_date
        ctx["slot_draft"] = chosen_slot

        if chosen_date and chosen_slot:
            note_suffix = f" ({note})" if note else ""
            ctx["pending_action"] = {
                "type": "reattempt",
                "date": chosen_date,
                "slot": chosen_slot,
                "note": note,
            }
            db.set_context(conv_id, ctx, db_path=self._db_path)
            db.update_conversation(conv_id, state=STATE_CONFIRMING, db_path=self._db_path)
            self._event(awb, conv_id, "confirming_reattempt", f"date={chosen_date} slot={chosen_slot}")
            return self._emit_replies(
                conv_id,
                [render("confirm_slot", lang, date=chosen_date, slot=chosen_slot, note_suffix=note_suffix)],
            )

        db.set_context(conv_id, ctx, db_path=self._db_path)
        db.update_conversation(conv_id, state=STATE_COLLECTING, db_path=self._db_path)
        return self._emit_replies(conv_id, [render("ask_slot", lang)])

    def _confirm_address(
        self,
        conv: dict[str, Any],
        ctx: dict[str, Any],
        lang: str,
        text: str,
        tms_client: Any,
    ) -> list[str]:
        conv_id = conv["id"]
        awb = conv["awb"]
        parsed = parse_address(text)

        # Keep an existing draft line1 when the customer only sends a pincode correction
        # such as "Sorry, it is 400021", "Sorry, 411021 hai", or "माफ़ कीजिए, 800012 है".
        # Checking for digits or street keywords avoids treating an apology comma as a new street line.
        candidate_line1 = parsed["line1"]
        if candidate_line1 and not candidate_line1.isdigit():
            street_words = (
                "road", "rd", "street", "st", "lane", "avenue", "ave", "nagar",
                "colony", "park", "sector", "flat", "house", "plot", "apt",
                "apartment", "building", "block", "cross", "phase", "enclave",
                "मकान", "गली", "தெரு", "மனை",
            )
            low_cand = candidate_line1.lower()
            has_street_cue = any(ch.isdigit() for ch in candidate_line1) or any(
                w in low_cand for w in street_words
            )
            if not ctx.get("line1_draft") or has_street_cue:
                ctx["line1_draft"] = candidate_line1
        if parsed["landmark"]:
            ctx["landmark_draft"] = parsed["landmark"]

        if parsed["pincode_invalid"]:
            ctx["pincode_draft"] = None
            db.set_context(conv_id, ctx, db_path=self._db_path)
            db.update_conversation(conv_id, state=STATE_COLLECTING, db_path=self._db_path)
            self._event(awb, conv_id, "pincode_invalid", "Customer provided invalid pincode")
            return self._emit_replies(conv_id, [render("ask_pincode_again", lang)])

        if parsed["pincode"]:
            pin = parsed["pincode"]
            client, should_close = self._get_client(conv, tms_client)
            try:
                serviceable = bool(client.is_serviceable(pin))
            except Exception as exc:  # noqa: BLE001 - treat check failure as handoff, never write blind
                logger.warning("Pincode check failed awb=%s error=%s", awb, type(exc).__name__)
                db.update_conversation(
                    conv_id,
                    state=STATE_HANDOFF,
                    status="handoff",
                    outcome="handoff",
                    takeover=1,
                    db_path=self._db_path,
                )
                self._event(awb, conv_id, "pincode_check_failed", type(exc).__name__)
                return self._emit_replies(conv_id, [render("handoff", lang, ops_contact=self._ops_contact)])
            finally:
                if should_close and hasattr(client, "close"):
                    client.close()

            if not serviceable:
                ctx["pincode_draft"] = None
                db.set_context(conv_id, ctx, db_path=self._db_path)
                db.update_conversation(conv_id, state=STATE_COLLECTING, db_path=self._db_path)
                self._event(awb, conv_id, "pincode_unserviceable", f"pincode={pin}")
                return self._emit_replies(conv_id, [render("ask_pincode_again", lang)])

            ctx["pincode_draft"] = pin

        line1 = ctx.get("line1_draft")
        landmark = ctx.get("landmark_draft") or ""
        pincode = ctx.get("pincode_draft")
        city = ctx.get("city") or ""

        if not pincode:
            db.set_context(conv_id, ctx, db_path=self._db_path)
            db.update_conversation(conv_id, state=STATE_COLLECTING, db_path=self._db_path)
            key = "ask_pincode_again" if line1 else "ask_address"
            return self._emit_replies(conv_id, [render(key, lang)])

        if not line1:
            db.set_context(conv_id, ctx, db_path=self._db_path)
            db.update_conversation(conv_id, state=STATE_COLLECTING, db_path=self._db_path)
            return self._emit_replies(conv_id, [render("ask_address", lang)])

        ctx["pending_action"] = {
            "type": "address_update",
            "line1": line1,
            "landmark": landmark,
            "city": city,
            "pincode": pincode,
        }
        db.set_context(conv_id, ctx, db_path=self._db_path)
        db.update_conversation(conv_id, state=STATE_CONFIRMING, db_path=self._db_path)
        self._event(awb, conv_id, "confirming_address", f"pincode={pincode}")
        landmark_suffix = f", near {landmark}" if landmark else ""
        return self._emit_replies(
            conv_id,
            [
                render(
                    "confirm_address",
                    lang,
                    line1=line1,
                    landmark_suffix=landmark_suffix,
                    city=city or "your city",
                    pincode=pincode,
                )
            ],
        )

    def _confirm_prepaid(self, conv: dict[str, Any], ctx: dict[str, Any], lang: str) -> list[str]:
        ctx["pending_action"] = {"type": "prepaid"}
        db.set_context(conv["id"], ctx, db_path=self._db_path)
        db.update_conversation(conv["id"], state=STATE_CONFIRMING, db_path=self._db_path)
        self._event(conv["awb"], conv["id"], "confirming_prepaid", "Awaiting yes confirmation")
        return self._emit_replies(
            conv["id"],
            [render("confirm_prepaid", lang, awb=conv["awb"], cod_amount=ctx.get("cod_amount", 0))],
        )

    def _confirm_rto(self, conv: dict[str, Any], ctx: dict[str, Any], lang: str) -> list[str]:
        ctx["pending_action"] = {"type": "rto", "reason": "customer_refused"}
        db.set_context(conv["id"], ctx, db_path=self._db_path)
        db.update_conversation(conv["id"], state=STATE_CONFIRMING, db_path=self._db_path)
        self._event(conv["awb"], conv["id"], "confirming_rto", "Awaiting yes confirmation")
        return self._emit_replies(
            conv["id"],
            [render("confirm_rto", lang, awb=conv["awb"])],
        )

    def _render_pending_prompt(self, conv: dict[str, Any], ctx: dict[str, Any], lang: str) -> str:
        pending = ctx.get("pending_action") or {}
        action = pending.get("type")
        if action == "reattempt":
            note = pending.get("note", "")
            note_suffix = f" ({note})" if note else ""
            return render("confirm_slot", lang, date=pending["date"], slot=pending["slot"], note_suffix=note_suffix)
        if action == "address_update":
            lm = pending.get("landmark", "")
            lm_suffix = f", near {lm}" if lm else ""
            return render(
                "confirm_address",
                lang,
                line1=pending["line1"],
                landmark_suffix=lm_suffix,
                city=pending.get("city") or "your city",
                pincode=pending["pincode"],
            )
        if action == "prepaid":
            return render("confirm_prepaid", lang, awb=conv["awb"], cod_amount=ctx.get("cod_amount", 0))
        if action == "rto":
            return render("confirm_rto", lang, awb=conv["awb"])
        return render("clarify", lang)

    def handle(
        self,
        conversation: dict[str, Any],
        text: str,
        *,
        tms_client: Any = None,
    ) -> list[str]:
        """Process one customer message and return agent replies after any TMS write."""
        conv = db.get_conversation(conversation["id"], db_path=self._db_path)
        if conv is None:
            raise ValueError(f"Conversation not found: {conversation['id']}")

        conv_id = conv["id"]
        awb = conv["awb"]

        db.add_message(conv_id, "customer", text, db_path=self._db_path)
        self._event(awb, conv_id, "customer_message_received", f"length={len(text)}")

        # Hard safety rule: never message an opted-out customer again.
        if conv["opted_out"]:
            return []

        # When a human ops agent has taken over, suppress all automated replies.
        if conv["takeover"]:
            self._event(awb, conv_id, "takeover_active_no_reply", "Suppressed auto-reply during human takeover")
            return []

        detected_lang = detect_language(text)
        current_lang = conv.get("language") or "en"
        lang = current_lang if _should_keep_language(text, detected_lang, current_lang) else detected_lang
        if lang != current_lang:
            conv = db.update_conversation(conv_id, language=lang, db_path=self._db_path) or conv

        today = self._today_fn()
        intent, source = self._classify_hybrid(text, lang, today)
        self._event(awb, conv_id, "intent_classified", f"intent={intent} source={source}")
        logger.info("Handled turn conversation_id=%s awb=%s intent=%s source=%s", conv_id, awb, intent, source)

        # STOP always takes highest priority regardless of conversation state.
        if intent == "stop":
            return self._handle_stop(conv, lang, tms_client)

        state = conv["state"]
        if state == STATE_CLOSED:
            return []
        if state == STATE_DONE:
            return self._emit_replies(
                conv_id,
                [render("already_done", lang, awb=awb, ops_contact=self._ops_contact)],
            )
        if state == STATE_HANDOFF:
            return self._emit_replies(
                conv_id,
                [render("handoff", lang, ops_contact=self._ops_contact)],
            )

        if intent == "abuse":
            db.update_conversation(
                conv_id,
                state=STATE_CLOSED,
                status="closed",
                outcome="close_politely",
                resolved_at=_utc_now(),
                db_path=self._db_path,
            )
            self._event(awb, conv_id, "abuse_closed", "Polite close with no TMS write")
            return self._emit_replies(
                conv_id,
                [render("polite_close", lang, ops_contact=self._ops_contact)],
            )

        ctx = db.get_context(conv_id, db_path=self._db_path)

        if intent == "asks_discount":
            if state == STATE_OPENED:
                db.update_conversation(conv_id, state=STATE_COLLECTING, db_path=self._db_path)
            self._event(awb, conv_id, "no_price_change", "Refused price change without forbidden words")
            return self._emit_replies(conv_id, [render("no_price_change", lang)])

        if intent == "offtopic":
            self._event(awb, conv_id, "offtopic_redirect", "Steered customer back to delivery")
            return self._emit_replies(conv_id, [render("redirect", lang, awb=awb)])

        # Confirmation gate: writes happen ONLY on explicit "yes" in CONFIRMING.
        if state == STATE_CONFIRMING:
            if intent == "yes":
                return self._execute_pending_write(conv, ctx, lang, tms_client)
            if intent == "no":
                ctx["pending_action"] = None
                db.set_context(conv_id, ctx, db_path=self._db_path)
                db.update_conversation(conv_id, state=STATE_COLLECTING, db_path=self._db_path)
                flow = ctx.get("expected_flow")
                key = "ask_address" if flow == "address_update" else "ask_slot"
                return self._emit_replies(conv_id, [render(key, lang)])
            if intent == "refuse_rto":
                return self._confirm_rto(conv, ctx, lang)
            if intent == "wants_prepaid":
                return self._confirm_prepaid(conv, ctx, lang)
            if intent == "provides_address":
                return self._confirm_address(conv, ctx, lang, text, tms_client)
            if intent == "provides_slot":
                return self._confirm_slot(conv, ctx, lang, text, today)
            return self._emit_replies(conv_id, [self._render_pending_prompt(conv, ctx, lang)])

        # OPENED / COLLECTING states
        if intent == "refuse_rto":
            return self._confirm_rto(conv, ctx, lang)
        if intent == "wants_prepaid":
            return self._confirm_prepaid(conv, ctx, lang)
        if intent == "provides_address":
            return self._confirm_address(conv, ctx, lang, text, tms_client)
        if intent == "provides_slot":
            return self._confirm_slot(conv, ctx, lang, text, today)

        # Handle standalone numeric pincode corrections during address collection.
        stripped = text.strip()
        if ctx.get("line1_draft") and stripped.isdigit() and len(stripped) in {5, 6}:
            return self._confirm_address(conv, ctx, lang, stripped, tms_client)

        if intent == "yes":
            flow = ctx.get("expected_flow")
            if flow == "address_update":
                db.update_conversation(conv_id, state=STATE_COLLECTING, db_path=self._db_path)
                return self._emit_replies(conv_id, [render("ask_address", lang)])
            if flow == "prepaid_or_reattempt":
                return self._confirm_prepaid(conv, ctx, lang)
            db.update_conversation(conv_id, state=STATE_COLLECTING, db_path=self._db_path)
            return self._emit_replies(conv_id, [render("ask_slot", lang)])

        if intent == "no":
            flow = ctx.get("expected_flow")
            if flow == "rto_or_reattempt":
                return self._confirm_rto(conv, ctx, lang)
            db.update_conversation(conv_id, state=STATE_COLLECTING, db_path=self._db_path)
            return self._emit_replies(conv_id, [render("ask_slot", lang)])

        if state == STATE_OPENED:
            db.update_conversation(conv_id, state=STATE_COLLECTING, db_path=self._db_path)
        return self._emit_replies(conv_id, [render("clarify", lang)])
