# Architecture Overview

Status: **Initial foundation (Day 1).**

```
[ React + Vite Ops Console ]
            |
         (HTTP/JSON)
            v
[ FastAPI Backend ]  --->  [ MongoDB 7 (AsyncMongoClient) ]
   |     |     |
   |     |     +-------->  [ Redis 7 / Celery Workers (planned) ]
   |     +-------------->  [ LangGraph Agent (skeleton only) ]
   +-------------------->  [ TMS HTTPX Client (placeholder only) ]
```

## Module Responsibilities

- `backend/app/main.py`: FastAPI initialization, CORS, exception handlers, lifespan management.
- `backend/app/core/`: Centralized Pydantic Settings (`config.py`) and logging (`logging.py`).
- `backend/app/api/`: Router registration and HTTP route handlers (`health`, `shipments`, `conversations`).
- `backend/app/database/`: MongoDB lifecycle (`mongodb.py`), collection registry, and provisional document models (`models/`).
- `backend/app/integrations/tms_client.py`: Async HTTPX skeleton with timeout, structured errors, and retry/rate-limit hook (no endpoints implemented yet).
- `backend/app/agent/`: Minimal LangGraph `StateGraph` skeleton (`state.py`, `graph.py`, `nodes.py`, `tools.py`, `prompts.py`).
- `backend/app/services/`: Future domain services (business rules, PII redaction, idempotency orchestration).
- `backend/app/workers/`: Future Celery tasks (NDR polling, single reminder dispatch, retries).
- `frontend/`: Responsive logistics SaaS shell with Dashboard, Shipments, Conversations, and Settings views.
- `evaluation/`: Future evaluation harness for the 300 labelled conversations.

## Key Safety Boundaries (To Enforce During Implementation)
1. PII redaction gate before any third-party LLM call.
2. Idempotency-Key persistence in `tms_operations` before every TMS mutation.
3. Policy/tool validation preventing unauthorized discounts, refunds, Sunday slots, or unserviceable pincodes.
4. Immediate STOP opt-out enforcement prior to outbound messaging.
