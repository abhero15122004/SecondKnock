# Dellivery NDR Rescue

An AI-powered, multilingual Non-Delivery Report (NDR) resolution platform for Dellivery.

> **Status:** Day 4 application complete: multilingual agent, TMS write-back, reminders, operations API and console. Messaging and voice sending are still mocked, and the 300-conversation evaluation engine is still to come.

## Technology Stack

- **Backend:** Python 3.12, FastAPI, Uvicorn, Pydantic v2, Pydantic Settings, HTTPX, PyMongo (`AsyncMongoClient`), Redis, Celery, python-dotenv, pytest, pytest-asyncio
- **AI Agent:** LangGraph, LangChain, langchain-openai, OpenAI SDK
- **Frontend:** React 18, TypeScript, Vite 6, Tailwind CSS v4, React Router v7, Axios, Recharts, Lucide React
- **Infrastructure:** Docker, Docker Compose, MongoDB 7, Redis 7, Git

## Repository Structure

```
dellivery-ndr-rescue/
├── backend/
│   ├── app/
│   │   ├── api/routes/         # chat.py, ops.py, shipments.py, conversations.py, health.py
│   │   ├── agent/              # LangGraph agent: prompts, nodes, graph, safety rules
│   │   ├── core/               # config.py, security.py (API key), logging.py (PII masking)
│   │   ├── database/           # mongodb.py, indexes.py, models/
│   │   ├── integrations/tms/   # HTTPX client, rate limiter, retries
│   │   ├── services/           # chat, resolution, timeline, operations
│   │   └── workers/            # Celery reminders and voice fallback
│   ├── tests/                  # pytest unit & integration tests
│   ├── requirements.txt
│   └── Dockerfile
├── frontend/                   # React + TypeScript + Vite operations console
├── datasets/
│   ├── raw/                    # Supplied pilot files (ignored by Git)
│   └── analysis/               # Generated JSON/CSV statistics (PII-free)
├── scripts/
│   ├── analyze_datasets.py     # Reusable JSONL dataset analyzer
│   └── smoke_day4.py           # Live check against MongoDB, Redis, TMS sandbox and OpenAI
├── evaluation/                 # Future 300-conversation eval harness
├── docs/
│   ├── discovery.md            # M1 Discovery Note (<= 2 pages)
│   ├── tms_api_discovery.md    # TMS sandbox inspection & unresolved items
│   ├── day1_progress.md        # Day 1 inspection & verification log
│   ├── architecture.md
│   └── database_design.md
├── .env.example
├── .gitignore
├── docker-compose.yml
├── Makefile
└── README.md
```

## Prerequisites

- Python **3.12**
- Node.js **20+** and npm
- Docker Desktop (with Docker Compose v2) for MongoDB, Redis, or full-stack containers

## Environment Setup

```powershell
Copy-Item .env.example .env
```
Fill in values in `.env` as needed. Never commit `.env` or API keys.

## Backend Startup

```powershell
cd backend
.\.venv\Scripts\Activate.ps1
uvicorn app.main:app --workers 1 --host 0.0.0.0 --port 8000
```

**Always run one worker.** Turns of a conversation are queued with an in-process lock (`app/services/chat.py`), so that two quick messages cannot overwrite each other's state. A second worker has its own lock and would break this. The TMS rate limiter is also per process, so extra workers could go over the 30 requests per minute the TMS allows for each key. For development, `--reload` instead of `--workers 1` also runs a single worker.

**Planned upgrade for several workers:** replace the in-process lock with a Redis lock per conversation (with an expiry that is renewed while a turn runs), and move the rate limiter to Redis so that all processes share one budget.

Reminders need Redis and a Celery worker in a second terminal (`--pool=solo` is required on Windows):

```powershell
celery -A app.workers.celery_app worker --pool=solo
```

Set `APP_API_KEY` (and the same value in `VITE_APP_API_KEY`) to require a key on all `/api` routes. It may be empty only when `APP_ENV` is `development`, `dev`, `local` or `test`.

Endpoints:
- `GET /health` — independent application, MongoDB, and Redis status (`200` healthy, `503` degraded)
- `POST /api/chat/{awb}/message` — accept a customer message (`202`); the agent answers in the background
- `GET /api/chat/{awb}/history` — messages, `turn_status` and extracted details; poll it while `turn_status` is `processing`
- `POST /api/ops/sync-ndr` — import NDR events from the TMS
- `GET /api/shipments` — paginated list with `awb` search and `brand`, `ndr_reason`, `language`, `status`, `date_from`, `date_to` filters
- `GET /api/shipments/{awb}` — shipment, chat, timeline and TMS operations, or `404`
- `POST /api/shipments/{awb}/takeover` — pause (`{"active": true}`) or release the agent
- `POST /api/shipments/{awb}/reply` — send a reply written by a person
- `GET /api/metrics` — dashboard metrics
- `GET` / `PUT /api/brands/{brand_id}/config` — agent tone, allowed actions and languages
- `GET /api/conversations/{conversation_id}` — conversation + message history or `404`

## Frontend Startup

```powershell
cd frontend
npm install
npm run dev
```
Runs at `http://localhost:5173`.

## Docker Compose Startup

```bash
docker compose config --quiet
docker compose up --build
```
Stop services with `docker compose down`.

## Testing Instructions

```powershell
cd backend
.\.venv\Scripts\pytest.exe -q tests
```
These tests use fakes and never call OpenAI, the TMS, MongoDB or Redis.

### Live smoke test

With MongoDB, Redis and the API (`--workers 1`) running, and the TMS and OpenAI keys in `.env`:

```powershell
.\backend\.venv\Scripts\python.exe scripts\smoke_day4.py
```
It syncs one page of NDRs, creates a sandbox shipment for each language and runs a two-message conversation on it. It makes about 16 short OpenAI calls and stops if `TMS_BASE_URL` is not the sandbox.

## Dataset Analysis

```powershell
.\backend\.venv\Scripts\python.exe scripts\analyze_datasets.py
```
Writes PII-free JSON and CSV summaries to `datasets/analysis/`.

## Documentation Links

- [M1 Discovery Note](docs/discovery.md)
- [TMS API Discovery](docs/tms_api_discovery.md)
- [Day 1 Progress Report](docs/day1_progress.md)
- [Architecture Overview](docs/architecture.md)
- [Database Design](docs/database_design.md)
