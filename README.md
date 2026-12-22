# Dellivery NDR Rescue

An AI-powered, multilingual Non-Delivery Report (NDR) resolution platform for Dellivery.

> **Status:** Day 1 Discovery & Backend Foundation complete. Complete LangGraph agent workflows, live TMS operations, and the 300-conversation evaluation engine belong to Days 2–5.

## Technology Stack

- **Backend:** Python 3.12, FastAPI, Uvicorn, Pydantic v2, Pydantic Settings, HTTPX, PyMongo (`AsyncMongoClient`), Redis, Celery, python-dotenv, pytest, pytest-asyncio
- **AI Agent (skeleton only):** LangGraph, LangChain, langchain-openai, OpenAI SDK
- **Frontend:** React 18, TypeScript, Vite 6, Tailwind CSS v4, React Router v7, Axios, Recharts, Lucide React
- **Infrastructure:** Docker, Docker Compose, MongoDB 7, Redis 7, Git

## Repository Structure

```
dellivery-ndr-rescue/
├── backend/
│   ├── app/
│   │   ├── api/routes/         # health.py, shipments.py, conversations.py
│   │   ├── agent/              # LangGraph skeleton (Day 2/3)
│   │   ├── core/               # config.py, logging.py (PII masking), exceptions.py
│   │   ├── database/           # mongodb.py, indexes.py, models/
│   │   ├── integrations/tms/   # HTTPX client foundation & README.md
│   │   ├── services/           # Future domain services
│   │   └── workers/            # Future Celery tasks
│   ├── tests/                  # pytest unit & integration tests
│   ├── requirements.txt
│   └── Dockerfile
├── frontend/                   # React + TypeScript + Vite operations console
├── datasets/
│   ├── raw/                    # Supplied pilot files (ignored by Git)
│   └── analysis/               # Generated JSON/CSV statistics (PII-free)
├── scripts/analyze_datasets.py # Reusable JSONL dataset analyzer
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
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

Endpoints:
- `GET /health` — independent application, MongoDB, and Redis status (`200` healthy, `503` degraded)
- `GET /api/shipments` — paginated shipment list (`limit`, `skip`, `status`, `brand_id`, `awb`)
- `GET /api/shipments/{awb}` — single shipment lookup or `404`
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
.\.venv\Scripts\pytest.exe -v tests
```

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
