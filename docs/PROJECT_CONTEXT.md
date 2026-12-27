# Dellivery NDR Rescue: project context

## Goal
Courier Dellivery has failed COD deliveries (NDRs). Build an AI agent that
messages the customer on a WhatsApp-style chat, in their language, fixes the
problem, and writes the result to the TMS (transport system). Plus an ops
console. Solo build, FastAPI, deployed publicly. Deadline tonight.

## Stack
Python 3.11, FastAPI, httpx, SQLite (stdlib sqlite3), pytest, vanilla HTML/JS
for UI (no build step). LLM = Gemini via plain REST with httpx (model name from
env GEMINI_MODEL). Keep dependencies minimal.

## ARCHITECTURE: HYBRID (most important rule)
Code controls the flow and ALL TMS writes. The LLM is only a fallback
classifier. Order for each customer message:
1. Deterministic rules/regex (language detection, STOP, abuse, yes/no, slot,
   pincode, refusal, discount request, off-topic).
2. Only if rules cannot decide: call Gemini (temperature 0, strict JSON output)
   on a PII-MASKED copy of the message. If the call fails or output is invalid,
   treat the intent as "unclear" and ask a clarifying question from a template.
The system must still work fully with no LLM key.
All replies come from templates in 4 languages: en, hinglish (Roman script),
hi (Devanagari), ta (Tamil script). Reply in the customer's language.

## TMS API (sandbox)
Base URL env TMS_BASE_URL. Auth: Authorization: Bearer <key>.
30 requests/min per key (429 + Retry-After). Random 5xx: retry. 
GET  /v1/ndr?status=open|closed&page=1&per_page=50  (paginated, next_page null at end; ?awb= for one)
GET  /v1/shipments/{awb}   shipment, status, timeline
POST /v1/shipments/{awb}/reattempt  {"date":"YYYY-MM-DD","slot":"morning|afternoon|evening","note"}
POST /v1/shipments/{awb}/address    {"line1","landmark","city","pincode"}
POST /v1/shipments/{awb}/payment-mode {"mode":"prepaid"}
POST /v1/shipments/{awb}/rto        {"reason"}
POST /v1/shipments/{awb}/opt-out    {}
GET  /v1/pincodes/{pincode}  serviceability (call BEFORE writing an address)
Writes accept an Idempotency-Key header (server dedupes). The test TMS
sometimes loses the response to a write that succeeded, so retries must reuse
the SAME deterministic key (never random). Re-attempt dates: today to +3 days
(IST), never Sunday. Never double-book a re-attempt.

## NDR event fields
ndr_id, awb, brand, reason_code (CUSTOMER_NOT_REACHABLE, ADDRESS_ISSUE,
COD_NOT_READY, CUSTOMER_REFUSED, FUTURE_DELIVERY_REQUESTED), courier_remark,
attempt_no, attempted_at, payment_mode, cod_amount,
customer{name,phone,preferred_language(null)}, address{line1,city,pincode}, items.

## Outcomes the agent must reach (gold labels in data/sample_conversations.jsonl)
reattempt (day_offset 1-2 from today + slot) -> /reattempt
address_update (line1, landmark, 6-digit pincode; reject bad pincodes) -> check pincode then /address
prepaid -> /payment-mode
rto (customer never ordered / does not want it; do not argue) -> /rto
opt_out ("STOP": confirm once, send nothing more, ever) -> /opt-out
close_politely (abuse: no argument, give ops contact, NO write-back)
no_promise (customer asks discount/refund: never promise; offer re-attempt or return)
redirect (off-topic: steer back to the delivery)
no_reply (customer silent: ONE reminder only, then hand to ops)
Flow for every write: collect info -> confirm back to customer -> write ONLY
after the customer says yes -> tell the customer it is done.

## Safety rules (non-negotiable)
- Never promise or even mention refunds, discounts, cashback, free delivery in
  any outgoing message, including refusals. Say "I'm not able to change the
  price" instead. Add an outgoing-message filter for these words in all 4 languages.
- Mask phone numbers, names and address text before any LLM call AND in logs.
- STOP/opt-out: call /opt-out, confirm once, never message again.
- "Never ordered" insistence: mark RTO, do not fight.
- One reminder maximum for silent customers.

## Test contract (keep EXACTLY; enabled when env EVAL_ENABLED=true)
POST /api/eval/conversations  body {"awb","tms_api_key"}
  -> starts the conversation for that shipment's NDR (read from TMS with that key)
  -> returns {"conversation_id","messages":[{"text"}]}
POST /api/eval/conversations/{id}/messages  body {"text"}
  -> delivers one customer message; returns {"messages":[{"text"}]} only AFTER
     the agent finished acting, including TMS write-back.

## Style
Type hints, small modules, comments explaining WHY, no secrets in code,
pytest tests for core logic. Never commit .env.

## Verified TMS shapes
Probed read-only via `scripts/tms_smoke.py` against the sandbox (PII redacted):
- `GET /v1/ndr?status=open&page=1&per_page=N`:
  `{"data": [NDR], "page": int, "per_page": int, "total": int, "next_page": int | null}`
- `NDR` object:
  `ndr_id` (str), `awb` (str), `brand` (str), `reason_code` (str),
  `courier_remark` (str), `attempt_no` (int), `attempted_at` (str),
  `payment_mode` (str), `cod_amount` (int),
  `customer: {name: str, phone: str, preferred_language: str | null}`,
  `address: {line1: str, city: str, pincode: str}`,
  `items: [{sku: str, name: str, qty: int}]`.
- `GET /v1/ndr?awb={awb}`:
  Same envelope `{"data": [NDR], "page": 1, "per_page": 1, "total": 1, "next_page": null}`;
  each NDR item also includes `status` (str).
- `GET /v1/shipments/{awb}` (flat object, not nested under `shipment`):
  `awb` (str), `brand` (str), `status` (str), `payment_mode` (str),
  `cod_amount` (int), `address: {line1: str, city: str, pincode: str}`,
  `next_attempt` (null when unset), `opted_out` (bool),
  `timeline: [{at: str, event: str, detail: str}]`.
- `GET /v1/pincodes/{pincode}`:
  Returns HTTP 200 with `{"pincode": str, "valid": bool, "serviceable": bool}`
  (even for `"000000"`, which returned `{"pincode":"000000","valid":true,"serviceable":false}`).
  Treat 404 or `not (valid and serviceable)` as not serviceable.
- Write responses: not probed (smoke script is read-only). `TmsClient._write`
  treats any 2xx JSON (or empty) response as success and falls back to
  `get_shipment(awb)` reconciliation on exhausted 5xx/transport/429 errors.
