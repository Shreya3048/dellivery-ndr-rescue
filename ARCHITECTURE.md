# Architecture — Dellivery NDR Rescue

## 1. End-to-End Flow

```text
  +--------------------+
  |   TMS NDR Feed     |   GET /v1/ndr?status=open&page=N&per_page=50
  | (sandbox, 30 rpm)  |   GET /v1/ndr?awb={awb}
  +---------+----------+
            |
            v
  +---------+---------------------------------------------+
  |  Ingestion / Entrypoints (FastAPI, app/main.py)       |
  |  - Background Poller (app/poller.py, every 60s when   |
  |    POLLER_ENABLED=true) + single-reminder scheduler   |
  |  - Eval API (/api/eval/..., EVAL_ENABLED=true)        |
  |  - Chat & Console API (/api/console/...)              |
  +---------+---------------------------------------------+
            |
            v
  +---------+---------------------------------------------+
  |  Hybrid Conversation Engine (app/agent/engine.py)     |
  |  1. Opt-out & human-takeover guards                   |
  |  2. Language detection (en / hinglish / hi / ta)      |
  |  3. Deterministic rules/regex (intents, slots, addr)  |
  |     └─ ONLY if "unclear": Gemini REST fallback        |
  |        on mask_pii(text), temp=0, strict JSON, 5s TO  |
  |  4. State machine:                                    |
  |     OPENED -> COLLECTING -> CONFIRMING                |
  |            -> DONE | CLOSED | HANDOFF                 |
  |  5. Template renderer + outgoing safety filter        |
  |     (blocks discount/refund/cashback/free in 4 langs) |
  +----+--------------------------------------------+-----+
       |                                            |
       v                                            v
  +----+-----------------------+      +-------------+-------------------+
  | Chat Channel & Ops Console |      | TMS Write-Back (TmsClient)      |
  | - /chat (WhatsApp-style)   |      | - GET /v1/pincodes/{pin} FIRST  |
  | - /console (live ops UI,   |      | - POST /reattempt               |
  |   5s refresh, takeover,    |      | - POST /address                 |
  |   timeline, metrics)       |      | - POST /payment-mode            |
  | - Global PiiMaskingFilter  |      | - POST /rto                     |
  |   (app, root, uvicorn)     |      | - POST /opt-out                 |
  +----+-----------------------+      |   (Idempotency-Key + reconcile) |
       |                              +---------------------------------+
       v
  +----+-----------------------+
  | SQLite (data/app.db)       |
  | - conversations            |
  | - messages                 |
  | - events                   |
  | - conversation_context     |
  +----------------------------+
```

Every customer turn returns only **after** the engine persists messages/events and completes any required TMS call (including retries and reconciliation).

---

## 2. SQLite Data Model (`app/db.py`)

Uses stdlib `sqlite3` with a connection per call (`check_same_thread=False`, `PRAGMA foreign_keys = ON`) protected by a process-wide `threading.Lock` so concurrent FastAPI requests and the background poller never hit `"database is locked"`.

### `conversations`
| Column | Type | Notes |
| --- | --- | --- |
| `id` | `TEXT PRIMARY KEY` | UUID hex conversation ID. |
| `awb` | `TEXT NOT NULL` | Shipment tracking number (indexed). |
| `brand` | `TEXT` | Shipper brand name. |
| `reason_code` | `TEXT` | NDR reason (`CUSTOMER_NOT_REACHABLE`, `ADDRESS_ISSUE`, `COD_NOT_READY`, `CUSTOMER_REFUSED`, `FUTURE_DELIVERY_REQUESTED`). |
| `language` | `TEXT` | Active language (`en`, `hinglish`, `hi`, `ta`). |
| `state` | `TEXT NOT NULL` | `OPENED`, `COLLECTING`, `CONFIRMING`, `DONE`, `CLOSED`, or `HANDOFF`. |
| `status` | `TEXT NOT NULL` | `open`, `resolved`, `closed`, or `handoff`. |
| `customer_name` | `TEXT` | Stored for context; masked/omitted from logs. |
| `tms_api_key` | `TEXT` | Key used for write-backs (stripped from all `/api/console` responses). |
| `created_at` | `TEXT NOT NULL` | UTC ISO-8601 timestamp. |
| `resolved_at` | `TEXT` | UTC ISO-8601 timestamp when `DONE`/`CLOSED`. |
| `outcome` | `TEXT` | Final outcome (`reattempt`, `address_update`, `prepaid`, `rto`, `opt_out`, `close_politely`, `no_reply`, `handoff`). |
| `takeover` | `INTEGER NOT NULL` | `1` suppresses automated replies while a human owns the thread. |
| `reminder_sent` | `INTEGER NOT NULL` | `1` once the single allowed reminder has been sent. |
| `opted_out` | `INTEGER NOT NULL` | `1` permanently blocks all outgoing agent and human messages. |

### `messages`
| Column | Type | Notes |
| --- | --- | --- |
| `id` | `INTEGER PRIMARY KEY AUTOINCREMENT` | Chronological ordering key. |
| `conversation_id` | `TEXT NOT NULL` | FK → `conversations(id)` (indexed). |
| `sender` | `TEXT NOT NULL` | `CHECK (sender IN ('customer', 'agent', 'human'))`. |
| `text` | `TEXT NOT NULL` | Rendered message body. |
| `created_at` | `TEXT NOT NULL` | UTC ISO-8601 timestamp. |

### `events`
| Column | Type | Notes |
| --- | --- | --- |
| `id` | `INTEGER PRIMARY KEY AUTOINCREMENT` | Append-only timeline ordering key. |
| `awb` | `TEXT NOT NULL` | Shipment AWB (indexed). |
| `conversation_id` | `TEXT` | Associated conversation ID (indexed). |
| `type` | `TEXT NOT NULL` | Event name (e.g. `conversation_started`, `intent_classified`, `pincode_unserviceable`, `tms_write_ok`, `tms_write_failed`, `human_takeover`, `reminder_sent`). |
| `detail` | `TEXT` | Non-PII metadata (e.g. `intent=reattempt source=rules`, `action=prepaid reconciled=True`). |
| `created_at` | `TEXT NOT NULL` | UTC ISO-8601 timestamp. |

### `conversation_context` (engine scratchpad)
| Column | Type | Notes |
| --- | --- | --- |
| `conversation_id` | `TEXT PRIMARY KEY` | FK → `conversations(id)`. |
| `data_json` | `TEXT NOT NULL` | JSON drafts (`line1_draft`, `landmark_draft`, `pincode_draft`, `date_draft`, `slot_draft`, `pending_action`, `write_completed`, `reattempt_booked`). Keeps state durable across HTTP requests and restarts without altering the `conversations` schema. |
| `updated_at` | `TEXT NOT NULL` | UTC ISO-8601 timestamp. |

---

## 3. Idempotency-Key Scheme (`app/tms/client.py`)

Every TMS write computes a **deterministic** `Idempotency-Key` once *before* the retry loop and reuses that exact key on every retry. Random UUIDs are never used, because the sandbox can drop the response after committing a write.

| Write Method | Endpoint | `Idempotency-Key` |
| --- | --- | --- |
| `reattempt` | `POST /v1/shipments/{awb}/reattempt` | `{awb}:reattempt:{YYYY-MM-DD}:{slot}` |
| `update_address` | `POST /v1/shipments/{awb}/address` | `{awb}:address:{sha256_16}` (first 16 hex chars of SHA-256 over canonical lowercase `{line1, landmark, city, pincode}` JSON — no PII in key) |
| `set_prepaid` | `POST /v1/shipments/{awb}/payment-mode` | `{awb}:payment-mode:prepaid` |
| `mark_rto` | `POST /v1/shipments/{awb}/rto` | `{awb}:rto:{sha256_12}` (first 12 hex chars of SHA-256 over lowercase reason) |
| `opt_out` | `POST /v1/shipments/{awb}/opt-out` | `{awb}:opt-out` |

**Lost-response reconciliation**: If a write exhausts retries on `5xx`, `429`, or `httpx.TransportError`, `TmsClient._write()` calls `GET /v1/shipments/{awb}` and inspects top-level fields (`next_attempt`, `address`, `payment_mode`, `status`, `opted_out`) and `timeline` entries (`{at, event, detail}`).
- If the write already landed → returns `WriteResult(ok=True, reconciled=True)`.
- If not confirmed → returns `WriteResult(ok=False, reconciled=False)` so the engine moves the conversation to `HANDOFF` instead of claiming success.
- Once a conversation reaches `DONE`, the engine refuses to issue any further writes (`write_completed=True` / `reattempt_booked=True`).

---

## 4. Retry & Rate-Limit Design (`app/tms/client.py`)

- **Per-key sliding-window rate limiter**: Shared across all `TmsClient` instances using the same API key (keyed in memory by SHA-256 hash so raw bearer tokens are not retained as dict keys). Caps traffic at **28 requests / 60s** (safe buffer below the sandbox's 30 req/min limit). Thread-safe via `threading.Lock`; sleeps outside the lock so other threads are not stalled.
- **Timeout**: `15s` per HTTP request.
- **Retries**: Up to **6 retries** (7 total attempts):
  - `429 Too Many Requests`: honours the `Retry-After` header (supports both numeric seconds and HTTP-date format), falling back to exponential backoff if absent/invalid.
  - `5xx` and `httpx.TransportError`: exponential backoff `min(16.0, 0.5 * 2^attempt) + uniform(0, 0.5)` seconds.
  - Non-retryable `4xx` (except `429`): raises `TmsError` immediately with zero retries and no reconciliation.
- **Logging safety**: `PiiMaskingFilter` attaches globally across the `app`, root, and `uvicorn` handlers, preserving `record.args` shape (`tuple` or `dict`) so uvicorn's `AccessFormatter` never fails.

---

## 5. Trade-offs

| Decision | Chosen | Alternative | Why |
| --- | --- | --- | --- |
| **Intent routing** | Rules/regex first, Gemini REST fallback on PII-masked `unclear` text | LLM-only agent | Deterministic rules are instant, free (₹0), predictable, work with no LLM key, and scored 100% (300/300) on the sample dataset; the LLM stays an optional safety net for phrasing we didn't anticipate. |
| **Reply generation** | Reviewed templates in `en`, `hinglish`, `hi`, `ta` + outgoing safety filter | Free-form LLM generation | Zero hallucination risk and hard guarantee against mentioning forbidden discount/refund/cashback/free-delivery words in any language (even inside refusals). Lower polish for quirky banter, much higher safety. |
| **Database** | Stdlib `sqlite3` with per-call connection + lock | Postgres / SQLAlchemy | Zero external infra and minimal dependencies for a solo same-day build. Trades off horizontal multi-replica scaling (single-writer lock); clean helper boundary in `app/db.py` makes swapping to Postgres straightforward later. |
| **Customer channel** | Built-in vanilla HTML/JS `/chat` page + `/api/eval/...` | Real WhatsApp Business API | No Meta business verification, webhook TLS tunneling, or template-approval lag needed for the deliverable. Both UI and eval contract drive the exact same `ConversationEngine`. |
| **UI stack** | Zero-build static HTML/CSS/JS | React / Vite SPA | Fast to ship, zero Node toolchain, trivial to serve via FastAPI `FileResponse` / `StaticFiles`. Less rich component reuse than a full frontend framework. |

### What we chose not to build (and why)
- **Voice calls / IVR**: Out of scope; adds telephony, ASR/TTS latency, and cost outside the chat NDR flow.
- **Refunds, discounts, cashback, or free delivery**: Explicitly prohibited business/safety policy; blocked at both template and outgoing-filter level.
- **Payment gateway checkout**: Switching a shipment to `prepaid` updates the TMS payment mode after confirmation; integrating UPI/card collection links would require PCI/merchant onboarding.
- **Auth / SSO / RBAC on `/console`**: Omitted for a fast solo demo (`Test logins: none required`); would be required before exposing real customer data publicly.
- **Distributed task queue (Celery/Redis)**: A single daemon thread (`NdrPoller`) handles 60s polling and single-reminder checks cleanly for one instance.
