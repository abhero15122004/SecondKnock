# SecondKnock — Dellivery NDR Rescue

An AI agent that contacts customers after a failed delivery (NDR), in English, Hindi, Hinglish or Tamil. It agrees a new slot, corrects the address, switches to online payment or arranges a return, and writes the result to the Dellivery TMS. The operations team can watch every chat and take over.

## Live demo

- **Live Ops Console & Chat (Vercel):** https://second-knock.vercel.app/
- **Live Backend API (Render):** https://secondknock.onrender.com ([`/health`](https://secondknock.onrender.com/health), [`/docs`](https://secondknock.onrender.com/docs))
- **Source code (GitHub):** https://github.com/abhero15122004/SecondKnock
- **Automated Eval Hooks:** `POST /api/eval/conversations` and `POST /api/eval/conversations/{id}/messages` (`ENABLE_EVAL_HOOKS=true` on Render). See [Grading hooks](#grading-hooks)

If the backend has been idle, the first page can take about a minute to load.

### Test logins

**No login is needed.** The demo is open, so every page works straight away, including in an incognito window. `APP_API_KEY` protects `/api/*` on the backend, and the Vercel site sends it automatically (`VITE_APP_API_KEY`), so judges can open `/ops`, `/chat/<AWB>` and `/settings` directly. The grading hooks need only a TMS sandbox key.

| Page | Who uses it |
|---|---|
| `/ops` | NDR desk: live list, filters, metrics. Open a shipment to read its chat and take over |
| `/chat/<AWB>` | Customer. Copy an AWB from the list and write in English, Hindi, Hinglish or Tamil |
| `/settings` | Brand settings: tone, allowed actions, languages |

All data comes from the hackathon's TMS sandbox. `STOP` cannot be undone in the TMS, so use a shipment you do not need again.

## Feature status

| | Feature | Status |
|---|---|---|
| M1 | Discovery note | Done: [docs/discovery.md](docs/discovery.md) |
| M2 | TMS client: retries, backoff, rate limit, paging, safe repeat writes | Done |
| M3 | Agent: opening per failure reason, four languages, slot, address with pincode check, prepaid, read-back, polite closing | Done |
| M3 | One reminder when there is no reply | Done, shown in the web chat. Needs the Celery worker, which Docker Compose starts. The live demo runs without it |
| M4 | TMS write-back and a timeline per shipment | Done |
| M5 | Ops console: list, filters, chat view, takeover, metrics | Done |
| M6 | PII masking, no refund or discount promises, STOP | Done. Landmarks are not masked, see [Open legal question](#open-legal-question) |
| G1 | Evaluation on the 300 sample conversations, cost per rescue | Done: 300/300 with gpt-4o-mini on a simulated TMS, about ₹0.03 of OpenAI cost per rescue. [Report](docs/eval_report.md) |
| G2 | Settings per brand | Done |
| Bonus | Pincode serviceability check | Done. A pincode without 6 digits is asked for again |
| Bonus | Replies in Tamil and Hindi script | Done |
| Bonus | Voice call to customers who do not reply | **Simulated.** The step runs and is logged, but nobody is called |
| | Real WhatsApp messages | **Not built.** The channel is a web chat |

The 300 conversations were also used while improving the agent, so that score is not from unseen data. On 30 conversations written afterwards, the first run scored [29/30](docs/unseen_eval_report.md), and [30/30](docs/unseen_eval_rerun_report.md) after a fix. Later rules (Hinglish detection, city from the pincode, abuse, wrong pincodes) were checked with automated tests, not with another live run.

## Documentation

- [Discovery note](docs/discovery.md)
- [TMS API discovery](docs/tms_api_discovery.md)
- [Evaluation report](docs/eval_report.md) and [how to run it](evaluation/README.md)
- [Architecture, data model and trade-offs](ARCHITECTURE.md)

## Architecture

```
 Customer chat / Operations console  (React, Vite, Tailwind, Recharts)
                  |
          FastAPI, one worker  ----  MongoDB 7
            |            |
     LangGraph agent   Redis 7  ----  Celery worker (reminders, voice)
       |        |
    OpenAI   Dellivery TMS
```

- **The LLM only understands and phrases messages.** Python checks dates, pincodes and brand rules, and makes every TMS change.
- **No double booking.** Each write has an idempotency key. If a TMS response is lost, the shipment is checked before anything is sent again.
- **Safety.** STOP is detected without the LLM, confirmed once, and mutes all of the customer's shipments. Replies promising refunds, discounts or free delivery are blocked.

[More detail](ARCHITECTURE.md).

## Local setup

You need Python 3.12, Node.js 20+, and Docker Desktop for MongoDB and Redis.

```powershell
Copy-Item .env.example .env          # then fill in the keys, see Configuration
docker compose up -d mongodb redis

# Backend
cd backend
py -3.12 -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
.\.venv\Scripts\uvicorn.exe app.main:app --workers 1 --port 8000

# Reminders, in a second terminal (Windows needs --pool=solo)
cd backend
.\.venv\Scripts\celery.exe -A app.workers.celery_app worker --pool=solo

# Frontend, in a third terminal
cd frontend
npm install
npm run dev
```

| Address | What it is |
|---|---|
| `http://localhost:5173/ops` | Operations dashboard. Start with **Sync TMS NDRs** |
| `http://localhost:5173/chat/<AWB>` | What the customer sees. Opening an empty chat sends the first message |
| `http://localhost:8000/docs` | API reference |
| `http://localhost:8000/health` | Status of MongoDB, Redis and the TMS settings |

## Automatic outreach

Set `ENABLE_AUTO_POLL=true` and restart the API. Every `AUTO_POLL_INTERVAL_SECONDS` (5 minutes by default) it then:

1. Imports new open NDRs from the TMS.
2. Sends each new customer the first message, in their language, between 09:00 and 21:00 IST. NDRs found at night wait until morning.
3. Schedules one reminder. If there is still no reply, the case goes to the operations team under **Needs human**.

One run contacts at most 25 customers, and nobody gets the first message twice. Reminders need Redis and the Celery worker.

## Docker setup

Runs everything: MongoDB, Redis, backend, Celery worker and frontend.

```powershell
docker compose config --quiet        # checks the file
docker compose up --build -d
curl.exe http://localhost:8000/health
docker compose down                  # add -v to delete the data too
```

The containers use their own MongoDB and Redis addresses and ignore the `localhost` ones in `.env`. The frontend container serves the built site with nginx on any domain name, on port 5173 or the host's `PORT`. `VITE_API_BASE_URL` and `VITE_APP_API_KEY` become part of the build, so run `docker compose up --build` after changing them.

## Configuration

All settings are in `.env`, which Git ignores. Never commit it.

| Variable | Default | Purpose |
|---|---|---|
| `APP_NAME` | `Dellivery NDR Rescue` | Name shown in the API |
| `APP_ENV` | `development` | Without `APP_API_KEY`, only `development`, `dev`, `local` and `test` are open |
| `DEBUG` | `true` | Set to `false` when deployed |
| `API_PREFIX` | `/api` | Path of all API routes |
| `BACKEND_HOST`, `BACKEND_PORT` | `0.0.0.0`, `8000` | The port is used by the smoke test. Uvicorn takes its own options |
| `LOG_LEVEL` | `INFO` | Log detail |
| `APP_API_KEY` | empty | Key for all `/api` routes, sent as `X-API-Key` or `Authorization: Bearer` |
| `ENABLE_EVAL_HOOKS` | `false` | Opens the [grading hooks](#grading-hooks) |
| `CORS_ORIGINS` | `localhost:5173` | Websites allowed to call the API, separated by commas |
| `MONGODB_URI`, `MONGODB_DATABASE` | local, `dellivery_ndr_rescue` | Database |
| `MONGODB_SERVER_SELECTION_TIMEOUT_MS` | `3000` | How long to wait for MongoDB |
| `REDIS_URL` | local | Checked by `/health` |
| `CELERY_BROKER_URL`, `CELERY_RESULT_BACKEND` | local Redis | Reminder queue |
| `TMS_BASE_URL` | sandbox | TMS address |
| `TMS_API_KEY` | empty | Created with `POST /v1/sandbox/tenants` |
| `TMS_AUTH_HEADER_NAME`, `TMS_AUTH_SCHEME` | `Authorization`, `Bearer` | How the key is sent |
| `TMS_TIMEOUT_SECONDS`, `TMS_MAX_RETRIES` | `15.0`, `3` | Waiting and retries |
| `TMS_RATE_LIMIT_PER_MINUTE` | `28` | The TMS allows 30 per key. Higher values are lowered to 29 |
| `ENABLE_AUTO_POLL`, `AUTO_POLL_INTERVAL_SECONDS` | `false`, `300` | Checks the TMS for new failed deliveries and messages those customers first, 09:00–21:00 IST |
| `OPENAI_API_KEY`, `OPENAI_MODEL` | empty | Both are needed for the agent to answer |
| `COST_PER_AGENT_REPLY_INR`, `COST_PER_VOICE_CALL_INR` | `0.5`, `3.0` | **Assumed** prices behind the dashboard's cost estimate |
| `VITE_API_BASE_URL` | `http://localhost:8000` | API address used by the browser |
| `VITE_APP_API_KEY` | empty | Same value as `APP_API_KEY`. Visitors can read it in the browser |

## API

| Route | Purpose |
|---|---|
| `POST /api/chat/{awb}/start` | Send the first message of an empty chat |
| `POST /api/chat/{awb}/message` | Accept a customer message (`202`); the agent answers in the background |
| `GET /api/chat/{awb}/history` | Messages and status. Poll while `turn_status` is `processing` |
| `POST /api/ops/sync-ndr` | Import failed deliveries from the TMS |
| `GET /api/shipments`, `GET /api/shipments/{awb}` | Search and filter, or see one shipment in full |
| `POST /api/shipments/{awb}/takeover` | Pause the agent (`{"active": true}`) or release it |
| `POST /api/shipments/{awb}/reply` | Reply as a person |
| `GET /api/metrics` | Dashboard numbers |
| `GET`, `PUT /api/brands/{brand_id}/config` | Tone, allowed actions and languages |
| `GET /api/conversations/{conversation_id}` | One conversation with its messages |

`X-Brand-Id` or `X-Tenant-Id` limits a request to one brand.

## Grading hooks

For automated grading. Set `ENABLE_EVAL_HOOKS=true` and restart the API. These two routes need no `APP_API_KEY`; when disabled they return `404`.

**Start a conversation.** Reads the shipment and its open NDR from the TMS with the key you send, and returns the agent's first message.

```http
POST /api/eval/conversations
{"awb": "<AWB>", "tms_api_key": "<TMS sandbox key>"}

200 {"conversation_id": "eval-...", "messages": [{"text": "Hello! This is ..."}]}
```

**Send a customer message.** Waits for the whole turn, including the TMS change.

```http
POST /api/eval/conversations/{conversation_id}/messages
{"text": "Please deliver it tomorrow evening"}

200 {"messages": [{"text": "..."}]}
```

- After `STOP`, one confirmation is returned; later messages return `{"messages": []}`.
- Errors: `401` TMS key refused, `404` unknown AWB or conversation, `422` invalid request, `503` agent or database unavailable. Other TMS failures return their own status.
- Each start opens a new conversation. The TMS key is kept only in memory, never stored or logged, so conversations end when the API restarts.
- A turn can take up to a few minutes if the TMS limits the rate. Use a generous client timeout.
- Anyone with a valid sandbox key can use your OpenAI credit while this is on. Turn it off afterwards.

## Tests and evaluation

```powershell
backend\.venv\Scripts\pytest.exe -q backend\tests                          # 1,301 tests, no live services
npm --prefix frontend run build
backend\.venv\Scripts\python.exe -m evaluation.run_eval --mode mock         # rules only, free
backend\.venv\Scripts\python.exe -m evaluation.run_eval --mode live         # real model, uses OpenAI
backend\.venv\Scripts\python.exe -m evaluation.run_eval --mode live --dataset evaluation\unseen_eval.jsonl
backend\.venv\Scripts\python.exe scripts\smoke_day4.py                      # live end-to-end check
```

The smoke test needs the API, MongoDB and Redis running, plus TMS and OpenAI keys. It creates its own sandbox shipments. The first lines of the [evaluation report](docs/eval_report.md) say whether it came from a mock or a live run; mock scores do not measure the model.

## Known limitations

- **Messaging and voice are simulated.** Customers write in the web chat. Reminders appear in the web chat and voice calls are only logged; both are marked `dry_run`. Customer phone numbers are not stored, so a real channel needs them from the TMS.
- **No reminders on the live demo.** Render runs only the API there. Reminders and the simulated voice call need the Celery worker, so run the project with Docker Compose to see them.
- **Run one API worker.** Conversation locks and the TMS rate limiter live in one process. More workers could overwrite chats and exceed the TMS limit. The planned fix is a Redis lock per conversation and a shared rate limiter.
- **Demo-level access control.** There is one shared API key, visible in the browser, and callers choose their own brand. The `?token=` in chat links is passed on but not checked, so anyone with an AWB can open that chat. Real use needs user logins and signed links.
- **Automatic outreach is off by default.** Without `ENABLE_AUTO_POLL=true`, NDRs are synced with a button and the first message goes out when a chat is opened, at any hour. Even when it is on, messages only reach the web chat.
- **A scheduled reattempt is not a delivery.** The sandbox does not report deliveries, so rescue numbers count changes the TMS accepted.
- **Phone hashes are weak protection.** Customer-wide STOP stores an unsalted SHA-256 of the phone number, which can be reversed by trying every number.

### Open legal question

Phone numbers, emails, payment IDs, house numbers and street names are masked before text goes to OpenAI. **Public landmarks (such as a bank, school or temple) are not masked**, because the agent needs them to correct addresses, and a name typed into the chat is not detected. The client's rule is that no customer addresses reach third-party AI logs, so their legal team should approve this before launch.

## AI usage log

**In the product:** OpenAI `gpt-4o-mini` reads each customer message and phrases some replies. It never writes to the TMS.

**While building:**

| Date | Tool | Used for |
|---|---|---|
| 21–23 Dec 2026 | Gemini | Project setup, TMS client, first agent, chat and console |
| 24 Dec 2026 | Claude Code (Claude Opus 5.6) | Project review against the brief, agent fixes, read-back before TMS writes, evaluation runner and unseen test set, outreach and reminders, console changes, tests, CI, documentation |
| 25–26 Dec 2026 | Claude Code (Claude Opus 5.6) | Bug review and fixes (opt-outs, repeat failures, unclear replies, Hinglish and abuse detection, wrong pincodes), tests, deployment checks, `ARCHITECTURE.md`, `README.md` |

**How it was used:** the author set the tasks, chose the scope, tested the app by hand, reported bugs, approved the paid model runs, and decided what to publish and deploy. From 24 December, Claude Code wrote code, tests and documents from those instructions. The checks were the automated tests, the evaluation on labelled conversations and trials against the TMS sandbox.

## Repository

| Path | Contents |
|---|---|
| `backend/` | API, agent, TMS client, workers, tests |
| `frontend/` | Operations console and customer chat |
| `evaluation/` | Benchmark on 300 labelled conversations |
| `scripts/` | Smoke test and dataset analysis |
| `datasets/` | `raw/` is supplied data (the `.jsonl` files are ignored by Git), `analysis/` holds statistics without personal data |
| `ARCHITECTURE.md` | Diagrams, deployment, folder structure, data model, trade-offs |
| `docs/` | Discovery note, TMS contract, evaluation reports |
