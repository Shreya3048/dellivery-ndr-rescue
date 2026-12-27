# Dellivery NDR Rescue — Discovery Brief

## 1. Problem & Context
Failed Cash-on-Delivery (COD) attempts create Non-Delivery Reports (NDRs) for Courier Dellivery. Each unresolved NDR either incurs costly re-attempts or ends in Return-to-Origin (RTO). **Dellivery NDR Rescue** automates customer outreach in a WhatsApp-style chat across four languages (`en`, `hinglish`, `hi`, `ta`), confirms the customer's intent, and writes validated updates back to the TMS alongside an ops console for visibility and human takeover.

## 2. Users & Needs
| Stakeholder | Primary Need |
| --- | --- |
| **Customers** | Reply effortlessly in their own language/script (`en`, Roman Hinglish, Devanagari Hindi, Tamil), reschedule or fix an address without repeating themselves, switch to prepaid, cancel cleanly, or opt out (`STOP`). |
| **NDR Desk (Ops Agents)** | Live queue filtered by status/reason/brand/language, full conversation + shipment timeline, one-click human takeover/release, and safe manual replies without duplicate work. |
| **Ops Head** | Real-time tracking of contacted volume, rescue rate, median resolution time, SLA handoffs, and estimated LLM cost per rescued shipment. |
| **Brands (Shippers)** | Lower RTO rate without risking unauthorized price changes, refund/discount promises, or aggressive pushback on refused orders. |
| **TMS Engineers** | Strict rate-limit compliance (≤ 28 req/min/key against 30 req/min limit), retry/backoff on 5xx and `429 Retry-After`, deterministic `Idempotency-Key` writes, and pincode checks before address updates. |

## 3. Today's Manual Process
1. Failed COD attempts appear in the TMS as open NDRs (`CUSTOMER_NOT_REACHABLE`, `ADDRESS_ISSUE`, `COD_NOT_READY`, `CUSTOMER_REFUSED`, `FUTURE_DELIVERY_REQUESTED`).
2. Ops staff manually review remarks, contact customers by phone/chat (often only in English or mismatched language), and chase replies.
3. Valid updates (re-attempt date/slot, corrected address, prepaid switch, RTO, opt-out) are keyed back into the TMS by hand — introducing delays, missed Sunday/date-window rules, unserviceable pincodes, and occasional duplicate re-attempts.
4. No unified audit timeline links customer intent, reminders, human escalation, and TMS write confirmations.

## 4. Success Metrics
| Metric | Target | Measurement |
| --- | --- | --- |
| **RTO rate** | **31% → 24%** | Share of NDR shipments ending in RTO vs. rescued. |
| **Re-attempt success** | **> 70%** | Completed deliveries among re-attempts scheduled via the agent. |
| **Median time to resolve** | **< 2 hours** | Median `resolved_at - created_at` exposed in `GET /api/console/metrics`. |
| **Cost per rescued shipment** | **≤ ₹10** | LLM fallback calls × unit cost ÷ rescued shipments (`reattempt`, `address_update`, `prepaid`). Rules-first routing keeps most turns at ₹0 LLM cost. |

## 5. Scope vs. Explicit Non-Scope
### In scope (this release)
- Hybrid rules-first + PII-masked Gemini fallback classifier (`GEMINI_MODEL`, optional — runs with no LLM key).
- Template-driven replies in `en`, `hinglish`, `hi`, and `ta` with an outgoing safety filter.
- Full confirm-before-write state machine for `reattempt`, `address_update`, `prepaid`, `rto`, and `opt_out`.
- Rate-limited, retrying, idempotent TMS client with lost-response reconciliation and pre-write pincode checks.
- Background NDR poller (60s) with **at most one** reminder for silent customers before `HANDOFF`.
- Ops Console (`/console`) with metrics, filters, timeline, takeover/release, and manual reply; WhatsApp-style Customer Chat (`/chat`); exact eval API (`/api/eval/...`) gated by `EVAL_ENABLED=true`.

### Explicit non-scope
- **No voice calls / IVR.**
- **No discounts, refunds, cashback, or free delivery** — not even mentioned inside refusal messages.
- **No real WhatsApp Business provider / Meta webhook integration** (simulated via `/chat` and `/api/eval/...`).
- **No automated payment collection gateway** (only switches TMS payment mode to `prepaid` after confirmation).
- **No multi-tenant auth / SSO / RBAC** on the ops console.

## 6. Assumptions
- `customer.preferred_language` in TMS NDRs is typically `null`, so language is detected dynamically from each customer message.
- Sandbox TMS exposes paginated open NDRs (`data`, `next_page`), flat shipment objects with `timeline`, and HTTP 200 `{pincode, valid, serviceable}` pincode checks (verified via `scripts/tms_smoke.py`).
- All delivery scheduling uses **IST (UTC+05:30)**, allowing `today` through `+3 days`, never Sunday.
- When `EVAL_ENABLED=true`, callers supply `tms_api_key` per conversation and expect synchronous responses only after TMS writes complete.

## 7. Risks & Mitigations
| Risk | Mitigation |
| --- | --- |
| **TMS failures (429, 5xx, timeouts, lost responses)** | Shared thread-safe per-key sliding-window limiter (28 req/60s), exponential backoff + jitter (up to 6 retries), `Retry-After` compliance, and `get_shipment(awb)` timeline reconciliation on exhausted writes; unconfirmed writes move to `HANDOFF` instead of claiming success. |
| **Double-booked re-attempts / duplicate writes** | Deterministic `Idempotency-Key` built from action meaning (never random) reused on every retry; state machine blocks writes once `DONE` and tracks `reattempt_booked`. |
| **Wrong or unserviceable pincodes** | Regex rejects malformed/5-digit pincodes locally; `GET /v1/pincodes/{pincode}` runs *before* `/address` writes and rejects `404` or `not (valid and serviceable)`. Address drafts persist so customers only resend the corrected pincode. |
| **PII leakage (logs & external LLM)** | `mask_pii()` replaces phones, emails, and address segments *before* Gemini REST calls. Global `PiiMaskingFilter` attaches across `app`, root, and `uvicorn` handlers; `tms_api_key` is stripped from console API responses and never logged. |
| **Abusive users / escalation loops** | Deterministic abuse rules trigger `polite_close` with `OPS_CONTACT` and **no TMS write**; `"never ordered"` / refusal confirms RTO without arguing; `STOP` calls `/opt-out`, confirms once, and suppresses all future replies (including human console messages). |
| **Forbidden price/refund promises** | All outgoing messages come from reviewed templates and pass `assert_safe_outgoing()` blocking forbidden words across all 4 languages (`no_price_change` says *"I'm not able to change the price"*). |
| **Language coverage / mixed script** | Unicode script ranges (`U+0B80–U+0BFF` for `ta`, `U+0900–U+097F` for `hi`) + collision-safe Roman Hinglish keyword list; neutral replies (`ok`, `yes`, `STOP`, pincodes) preserve the active language. Rules-first fallback guarantees `unclear` clarifies politely instead of hallucinating. |
