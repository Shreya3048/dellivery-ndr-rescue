# Dellivery NDR Rescue

Multilingual WhatsApp-style AI agent and ops console for resolving failed COD deliveries (NDRs) for Courier Dellivery.

- **Hybrid control**: Deterministic rules/regex drive language detection, intent classification, state transitions, and all TMS writes. Gemini REST (`GEMINI_MODEL`) is called only as a fallback classifier on **PII-masked** text when rules return `unclear`. The service runs fully with no LLM key.
- **4 languages**: English (`en`), Hinglish (`hinglish`, Roman script), Hindi (`hi`, Devanagari), Tamil (`ta`, Tamil script) — all replies come from templates guarded by an outgoing safety filter.
- **Zero-build UI**: Vanilla HTML/JS served straight from FastAPI (`/console` and `/chat`).

## Architecture

```text
  Customer (/chat, /api/eval)          TMS Sandbox (30 req/min, 5xx retries)
              |                                  ^                |
              v                                  |                | GET /v1/ndr (poll)
     +-----------------+                         | POST writes    v
     |   FastAPI App   |                 (Idempotency-Key)  +-----------+
     |  /api/eval      |                         |          |  Poller   |
     |  /api/console   |                         |          | (60s + 1x |
     |  /console /chat |                         |          | reminder) |
     +-----------------+                         |          +-----------+
              |                                  |                |
              v                                  |                v
     +------------------------------------------------------------+
     |                    ConversationEngine                      |
     |  1. opt-out & takeover guards                              |
     |  2. detect_language (en / hinglish / hi / ta)              |
     |  3. rules intent classifier (app/agent/intents.py)         |
     |     └─ only if "unclear": Gemini REST on mask_pii(text)    |
     |  4. state machine: OPENED -> COLLECTING -> CONFIRMING      |
     |                    -> DONE | CLOSED | HANDOFF              |
     |  5. outgoing safety filter (blocks discount/refund/free/   |
     |     cashback promise words in all 4 languages)             |
     +------------------------------------------------------------+
              |
              v
     +-----------------+       +----------------------------------+
     |  SQLite (WAL-   |       |  Global PiiMaskingFilter         |
     |  safe lock)     |       |  masks phones, emails, addresses |
     |  conversations  |       |  across app, root & uvicorn logs |
     |  messages       |       +----------------------------------+
     |  events         |
     |  context        |
     +-----------------+
```

## Quick Start (Local)

```powershell
# 1. Install pinned dependencies
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# 2. Configure environment (never commit .env)
Copy-Item .env.example .env

# 3. Run the server
.\.venv\Scripts\uvicorn.exe app.main:app --host 0.0.0.0 --port 8000 --reload
```

Open:
- `http://localhost:8000/health` — liveness check (`{"status": "ok"}`)
- `http://localhost:8000/console` — Ops Console (metrics, filters, live 5s refresh, timeline, takeover/release, human messaging, manual ingest)
- `http://localhost:8000/chat` — WhatsApp-style customer chat backed by the same engine
- `/api/eval/conversations` & `/api/eval/conversations/{id}/messages` — mounted **only** when `EVAL_ENABLED=true`

## Environment Variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `TMS_BASE_URL` | `""` | Base URL for the Dellivery TMS sandbox API. |
| `TMS_API_KEY` | `""` | Bearer token for TMS polling and chat requests (eval calls supply their own key). |
| `GEMINI_API_KEY` | `""` | Optional Gemini API key. If empty, fallback classifier returns `unclear`. |
| `GEMINI_MODEL` | `""` | Optional Gemini model name (e.g. `gemini-2.0-flash`). |
| `EVAL_ENABLED` | `false` | Mounts exact external evaluation endpoints under `/api/eval`. |
| `POLLER_ENABLED` | `false` | Starts the 60s background NDR poller and single-reminder daemon thread. |
| `REMINDER_AFTER_SECONDS` | `600` | Silence window before the single reminder (and second window before `HANDOFF`). |
| `OPS_CONTACT` | `Dellivery support` | Contact name shown on polite-close and handoff messages. |
| `DB_PATH` | `data/app.db` | SQLite database file path. |
| `LOG_LEVEL` | `INFO` | Logging level for the `app` logger. |

The app starts cleanly with **only** `TMS_BASE_URL`, `TMS_API_KEY`, and `EVAL_ENABLED` set (LLM optional).

## Deployment

- **`Procfile`**: `web: uvicorn app.main:app --host 0.0.0.0 --port $PORT`
- **`render.yaml`**: Render Blueprint configured with pinned `requirements.txt`, health check `/health`, and the same start command.

## Tests & Evaluation

```powershell
# Run full unit test suite (no network required)
.\.venv\Scripts\python.exe -m pytest -v

# Probe real TMS sandbox response shapes (read-only, PII redacted)
.\.venv\Scripts\python.exe scripts\tms_smoke.py

# Replay gold dataset once placed at data/sample_conversations.jsonl
.\.venv\Scripts\python.exe scripts\eval_parsers.py
.\.venv\Scripts\python.exe scripts\eval_samples.py
```

## Key Design Decisions

- **Code owns control flow and writes**: The LLM never writes replies or calls the TMS; it only classifies ambiguous PII-masked messages into a fixed enum with `temperature: 0`, strict JSON, and a 5s timeout.
- **Deterministic idempotency + reconciliation**: Every TMS write derives a stable `Idempotency-Key` from the action meaning (e.g. `{awb}:reattempt:{date}:{slot}`, SHA-256 hash of normalized address fields). If retries exhaust on lost responses/5xx, `TmsClient` calls `GET /v1/shipments/{awb}` and inspects the timeline/fields before reporting failure, preventing double-bookings.
- **Confirm-before-write & IST scheduling**: Writes execute only after an explicit `yes` in `CONFIRMING`. Re-attempt dates are clamped to IST `today..+3 days` and never land on Sunday. Pincodes are validated as 6 digits and checked via `/v1/pincodes/{pincode}` *before* calling `/address`.
- **Non-negotiable safety guardrails**:
  - Outgoing template filter (`assert_safe_outgoing`) blocks discount/refund/cashback/free-delivery words in all 4 languages.
  - `PiiMaskingFilter` attaches globally across `app`, root, and `uvicorn` handlers, and `mask_pii()` runs before every Gemini call.
  - `STOP` opts out unconditionally, confirms once, and suppresses all future replies (including human console replies).
  - Abuse closes politely with `OPS_CONTACT` and zero TMS writes.
  - Silent customers receive at most one reminder before handoff to ops.
- **Minimal SQLite persistence**: Stdlib `sqlite3` with a connection per call, `check_same_thread=False`, and a process-wide lock avoids pool complexity and cross-thread errors for a solo deployment.
