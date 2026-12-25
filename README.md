# Dellivery NDR Rescue (SecondKnock)

An AI-powered, multilingual Non-Delivery Report (NDR) resolution platform for **Dellivery**. When Cash-on-Delivery (COD) orders fail on the first attempt (~18% failure rate, ₹150–₹200 RTO cost per parcel), the platform reaches customers on a WhatsApp-style chat in **English, Hindi, Hinglish, or Tamil**, resolves the issue with deterministic policy checks, writes confirmed actions idempotently back to the Dellivery TMS, and gives the operations desk live visibility with **Human Takeover**.

> **Pilot release:** WhatsApp and voice dispatch are simulated in the web channel (`dry_run`). See [Known limitations](#known-limitations) before production rollout.

---

## Live Demo & Submission Links

- **Live Ops Console & Customer Chat (Vercel):** https://second-knock.vercel.app/
- **Live Backend API (Render):** https://secondknock.onrender.com ([`/health`](https://secondknock.onrender.com/health), [`/docs`](https://secondknock.onrender.com/docs))
- **Public GitHub Repository:** https://github.com/abhero15122004/SecondKnock
- **Automated Grading Hooks:** `POST /api/eval/conversations` and `POST /api/eval/conversations/{id}/messages` (`ENABLE_EVAL_HOOKS=true` on Render). See [Grading hooks](#grading-hooks).

### Test Logins & Judge Quickstart

**No login is required.** Every page opens directly in an incognito window. `APP_API_KEY` protects `/api/*` on Render, and the Vercel frontend injects `VITE_APP_API_KEY` automatically.

| Page | Who Uses It | What to Try |
|---|---|---|
| [`/ops`](https://second-knock.vercel.app/ops) | **NDR Ops Desk** | View live KPIs, Recharts breakdowns, search/filter shipments, **Needs human** queue, and **Sync TMS NDRs** |
| [`/chat/<AWB>`](https://second-knock.vercel.app/chat/DLV3128100098) | **End Customer** | Opening an empty chat triggers the AI's first outreach message. Reply in English, Hindi, Hinglish, or Tamil, test invalid pincodes/Sundays, ask for a discount, or send `STOP` |
| [`/ops/<AWB>`](https://second-knock.vercel.app/ops/DLV3128100098) | **NDR Ops Desk** | Inspect extracted intent/outcome, `tms_operations` (`Idempotency-Key`), chronological `shipment_timeline`, and click **Take over** to reply as a human operator |
| [`/settings`](https://second-knock.vercel.app/settings) | **Brand Admin** | Configure per-brand `tone`, `allowed_actions`, and `languages` |

> **Note:** All data comes from the hackathon's TMS sandbox. `STOP` is permanent in the TMS sandbox for that AWB, so test `STOP` on a shipment you don't need again.

---

## Verified Benchmark & Test Highlights

- **300-Conversation Live Benchmark (`gpt-4o-mini`):** **100.0% (300/300)** outcome & field accuracy, **0** duplicate/extra TMS writes, **100%** `STOP` & no-promise compliance, **₹8.42** total OpenAI cost (~**₹0.03 per conversation** vs. ₹10 target). ([Report](docs/eval_report.md))
- **30-Case Unseen Adversarial Evaluation:** **29/30 (96.7%)** on initial run ([Report](docs/unseen_eval_report.md)), **30/30 (100%)** after final fixes ([Rerun Report](docs/unseen_eval_rerun_report.md)).
- **Automated Test Suite:** **1,081+ passing backend tests** (`pytest`) + zero-error TypeScript/Vite frontend build + GitHub Actions CI.

---

## Feature Status

| Requirement | Feature | Status |
|---|---|---|
| **M1** | Discovery note (users, manual process, metrics, scope, risks) | **Done** — [docs/discovery.md](docs/discovery.md) |
| **M2** | TMS client: per-key rate limit (`<30/min`), `Retry-After`, bounded backoff + jitter, pagination, idempotency | **Done** |
| **M3** | Multilingual agent (`en`, `hi`, `hinglish`, `ta`), failure-reason outreach, confirm-before-write, 1 reminder, polite refusal/abuse closure | **Done** |
| **M4** | Idempotent TMS write-back, `UNKNOWN` lost-response reconciliation, per-shipment `shipment_timeline` | **Done** |
| **M5** | Live Ops Console: search, filters, Needs Human queue, chat transcript, Human Takeover, KPIs & cost | **Done** |
| **M6** | PII masking (prompts & logs), no refund/discount promises, `STOP` opt-out | **Done** (see [Open legal question](#open-legal-question)) |
| **G1** | 300-conversation eval harness + ₹ cost per rescued shipment | **Done** — [docs/eval_report.md](docs/eval_report.md) |
| **G2** | Per-brand configuration (`tone`, `allowed_actions`, `languages`) | **Done** |
| **Bonus** | Pincode serviceability check (`GET /v1/pincodes/{pincode}`) | **Done (Live)** |
| **Bonus** | Native Hindi (Devanagari) & Tamil script replies | **Done (Live)** |
| **Bonus** | Outbound voice-call fallback after unanswered reminder | **Simulated** (`mock_place_call`, logged + timeline updated) |
| — | Live WhatsApp Business API | **Simulated** via WhatsApp-style web chat |

---

## Architecture

```text
Customer Chat / Ops Console  (React 18, TypeScript, Vite, Tailwind, Recharts)
            |
     FastAPI (--workers 1)  ──────  MongoDB 7 (shipments, ndr_events, chats, tms_operations, timeline)
       |              |
LangGraph Agent    Redis 7  ──────  Celery Worker (one-reminder policy, voice fallback)
   |        |
OpenAI    Dellivery TMS Sandbox
```

- **LLM for understanding & phrasing; Python for rules & writes:** Deterministic code validates IST dates (`today..+3 days`, no Sundays), 6-digit pincodes, brand rules, `STOP`, and outbound promise guards—then executes TMS writes only after explicit customer confirmation (`YES` / `HAAN`).
- **Zero double-booking:** Every write uses a deterministic SHA-256 `Idempotency-Key` stored in `tms_operations`. Lost TMS responses (`UNKNOWN`) are reconciled via `GET /v1/shipments/{awb}` before retrying.

See [ARCHITECTURE.md](ARCHITECTURE.md) for the full folder structure, data model, and design trade-offs.

---

## Documentation

- [Discovery Note (M1)](docs/discovery.md)
- [Architecture, Data Model & Trade-offs](ARCHITECTURE.md)
- [TMS API Discovery](docs/tms_api_discovery.md) & [TMS Contract](docs/tms_api_contract.md)
- [300-Conversation Evaluation Report](docs/eval_report.md) & [Unseen Rerun Report](docs/unseen_eval_rerun_report.md)
- [Evaluation Runner Guide](evaluation/README.md)

---

## Local Setup

Prerequisites: **Python 3.12**, **Node.js 20+**, and **Docker Desktop** (for MongoDB & Redis).

```powershell
Copy-Item .env.example .env          # fill in OPENAI_API_KEY, OPENAI_MODEL, TMS_API_KEY
docker compose up -d mongodb redis

# 1. Backend (Terminal 1)
cd backend
py -3.12 -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
.\.venv\Scripts\uvicorn.exe app.main:app --workers 1 --port 8000

# 2. Celery Worker for Reminders (Terminal 2; Windows requires --pool=solo)
cd backend
.\.venv\Scripts\celery.exe -A app.workers.celery_app worker --pool=solo

# 3. Frontend (Terminal 3)
cd frontend
npm install
npm run dev
```

| Local URL | Purpose |
|---|---|
| `http://localhost:5173/ops` | Operations Dashboard (click **Sync TMS NDRs** to import events) |
| `http://localhost:5173/chat/<AWB>` | Customer WhatsApp-style chat simulator |
| `http://localhost:8000/docs` | FastAPI Swagger documentation |
| `http://localhost:8000/health` | MongoDB, Redis, and TMS configuration health |

### Docker Compose (Full Stack)

```powershell
docker compose config --quiet
docker compose up --build -d
curl.exe http://localhost:8000/health
docker compose down
```

---

## Configuration (`.env.example`)

Copy `.env.example` to `.env` (never commit `.env`):

| Variable | Default | Purpose |
|---|---|---|
| `APP_NAME` | `Dellivery NDR Rescue` | Service display name |
| `APP_ENV` | `development` | `production` enforces `APP_API_KEY` on `/api/*` |
| `DEBUG` | `true` | Set `false` in production |
| `API_PREFIX` | `/api` | API router prefix |
| `BACKEND_HOST`, `BACKEND_PORT` | `0.0.0.0`, `8000` | Server bind address |
| `LOG_LEVEL` | `INFO` | Application log level |
| `APP_API_KEY` | *(empty)* | Shared key for `/api/*` (`X-API-Key` or `Authorization: Bearer`) |
| `ENABLE_EVAL_HOOKS` | `false` | Set `true` to enable `/api/eval/conversations` grading hooks |
| `CORS_ORIGINS` | `http://localhost:5173,...` | Allowed frontend origins (comma-separated, no trailing `/`) |
| `MONGODB_URI`, `MONGODB_DATABASE` | local, `dellivery_ndr_rescue` | MongoDB connection string & database name |
| `REDIS_URL`, `CELERY_BROKER_URL`, `CELERY_RESULT_BACKEND` | local Redis | Health check & Celery reminder queue |
| `TMS_BASE_URL` | `https://d2fx6o52qv8n2b.cloudfront.net` | Dellivery TMS sandbox URL |
| `TMS_API_KEY` | *(empty)* | Sandbox key from `POST /v1/sandbox/tenants` |
| `TMS_AUTH_HEADER_NAME`, `TMS_AUTH_SCHEME` | `Authorization`, `Bearer` | TMS auth header format |
| `TMS_TIMEOUT_SECONDS`, `TMS_MAX_RETRIES`, `TMS_RATE_LIMIT_PER_MINUTE` | `15.0`, `3`, `28` | TMS resilience & `<30/min` rate limit |
| `ENABLE_AUTO_POLL`, `AUTO_POLL_INTERVAL_SECONDS` | `false`, `300` | Optional background NDR sync + outreach (09:00–21:00 IST) |
| `OPENAI_API_KEY`, `OPENAI_MODEL` | *(empty)* | OpenAI credentials (e.g. `gpt-4o-mini`) |
| `COST_PER_AGENT_REPLY_INR`, `COST_PER_VOICE_CALL_INR` | `0.5`, `3.0` | Assumed dashboard cost rates |
| `VITE_API_BASE_URL`, `VITE_APP_API_KEY` | `http://localhost:8000`, *(empty)* | Frontend API base URL & key |

---

## Grading Hooks

Enabled when `ENABLE_EVAL_HOOKS=true` (returns `404` when `false`; bypasses `APP_API_KEY` so automated runners can call them directly):

```http
POST /api/eval/conversations
{"awb": "<AWB>", "tms_api_key": "<TMS sandbox key>"}
-> 200 {"conversation_id": "eval-...", "messages": [{"text": "..."}]}

POST /api/eval/conversations/{conversation_id}/messages
{"text": "Please deliver it tomorrow evening"}
-> 200 {"messages": [{"text": "..."}]}
```

- `tms_api_key` is kept strictly in memory per session and never persisted or logged.
- Turns execute synchronously until TMS write-back and verification complete.

---

## Tests & Evaluation

```powershell
backend\.venv\Scripts\pytest.exe -q backend\tests
npm --prefix frontend run build
backend\.venv\Scripts\python.exe -m evaluation.run_eval --mode live
backend\.venv\Scripts\python.exe -m evaluation.run_eval --mode live --dataset evaluation\unseen_eval.jsonl
```

---

## Known Limitations

- **Simulated channels:** Web chat stands in for WhatsApp Business API; reminders and voice calls are logged as `dry_run` (and Render Free has no background Celery worker).
- **Single API worker (`--workers 1`):** Conversation locks and per-key rate limiters are in-process; scaling horizontally requires moving both to Redis.
- **Demo authentication:** `APP_API_KEY` is exposed to the browser via `VITE_APP_API_KEY`, and `X-Brand-Id` is caller-supplied; real customers require user logins and signed chat links.
- **Reattempt vs. delivery:** The sandbox confirms scheduled reattempts/updates rather than final doorstep delivery.

### Open Legal Question

Phone numbers, emails, UPI/card numbers, house numbers, and street names are masked before reaching OpenAI. **Public landmarks** (e.g., bank, school, temple) remain unmasked so `address_update` can extract `landmark` accurately—to be signed off by Legal before launch.

---

## AI Usage Log

**In the product:** OpenAI `gpt-4o-mini` extracts structured intents/entities from PII-masked text and drafts replies; deterministic Python code enforces all rules and executes TMS writes.

**During development:**

| Date | Tool | Contribution |
|---|---|---|
| **21–23 Dec 2026** | Antigravity & Claude Code | Day 1–4 foundation: dataset analysis, TMS discovery, FastAPI/MongoDB/Redis setup, LangGraph agent, safety guards, idempotent TMS client, Ops Console, WhatsApp-style chat, and unit/integration tests |
| **24 Dec 2026** | Claude Code | Code audit fixes, confirm-before-write flow, reversible address masking, 300-conversation & 30-unseen-case eval harness, `/api/eval/conversations` hooks, CI, and documentation |
| **25 Dec 2026** | Antigravity & Claude Code | Edge-case bug fixes (opt-out isolation, Hinglish/abuse detection, invalid pincode clarification), Redis/Atlas/Render/Vercel deployment, `ARCHITECTURE.md`, and `README.md` |

All AI-generated code and prompts were directed, manually tested end-to-end against the live TMS sandbox and OpenAI, and verified with `1,081+` automated tests.
