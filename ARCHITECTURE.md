# Architecture

An AI agent rescues failed deliveries (NDRs) over a WhatsApp-style chat and writes the result to the Dellivery TMS. One rule shapes the design: **the LLM understands and phrases messages; Python decides and writes.**

## Diagram

```mermaid
flowchart TB
    Customer["Customer chat<br/>/chat/:awb"] --> API
    Desk["Operations console<br/>/ops, /shipments, /settings"] --> API
    Grader["Automated tests<br/>/api/eval/*"] --> API

    subgraph Backend
        API["FastAPI, one process"] --> Chat["Chat service<br/>one turn at a time per chat"]
        Chat --> Agent["LangGraph agent"]
        Agent --> Safety["STOP rules, PII masking,<br/>date, pincode and brand checks"]
        Agent --> Resolution["Resolution service<br/>write once, then verify"]
        API --> Sync["NDR sync and optional polling"]
        Resolution --> Client["TMS client<br/>rate limit, retries, paging"]
        Sync --> Client
    end

    Agent -->|masked text only| OpenAI["OpenAI gpt-4o-mini"]
    Client --> TMS["Dellivery TMS"]
    API <--> Mongo[("MongoDB")]
    API -->|delayed jobs| Redis[("Redis")]
    Redis --> Worker["Celery worker<br/>one reminder, simulated voice call"]
    Worker <--> Mongo
```

## Production deployment

```mermaid
flowchart LR
    Browser --> Vercel["Vercel<br/>React site"]
    Browser -->|"/api/* with X-API-Key"| Render["Render<br/>FastAPI, Docker"]
    Render --> Atlas[("MongoDB Atlas")]
    Render --> Redis[("Render Redis")]
    Render --> TMS["Dellivery TMS sandbox"]
    Render -->|masked text only| OpenAI["OpenAI"]
```

- Vercel serves only the static site: https://second-knock.vercel.app/. The browser calls the API on Render directly: https://secondknock.onrender.com.
- The Render container runs one API process. Reminders and the simulated voice call need the Celery worker, a separate process that `docker-compose.yml` starts and this setup does not include.

## One customer message

1. `POST /api/chat/{awb}/message` stores the message, cancels any waiting reminder and returns `202`.
2. A background turn takes the conversation's lock and reads every unanswered message.
3. Fixed rules look for STOP before any LLM call. It is confirmed once, then the chat is muted.
4. Phone numbers, payment IDs, house numbers and streets are masked. OpenAI returns the intent and details.
5. Python checks dates, pincodes, missing details and the brand's allowed actions.
6. The agent reads the action back. Nothing is written until the customer says yes (STOP acts at once).
7. The resolution service writes to the TMS and reports success only when the TMS confirms it.
8. The reply passes a guard that blocks refund, discount and free-delivery promises.

The agent graph (`backend/app/agent/graph.py`):

```mermaid
flowchart LR
    load_state --> pre_safety_stop
    pre_safety_stop -->|STOP or a person has taken over| persist_state
    pre_safety_stop --> llm_extract --> policy_check
    policy_check -->|details or yes missing| clarify_missing --> reply_generator
    policy_check -->|otherwise| tool_call --> reply_generator
    reply_generator --> persist_state
    persist_state -->|STOP| sync_opt_out
```

`tool_call` writes to the TMS only for a confirmed action. For anything else, such as an off-topic question, it changes nothing.

## When the TMS fails

| Problem | What happens |
|---|---|
| 30 requests a minute | The client stays at 28 per key and waits when it gets a `429` |
| Random `5xx` or a timeout | Retries with backoff, reusing the same `Idempotency-Key` |
| The write worked but the response was lost | The shipment is read back before anything is sent again |
| Same request twice | A unique `idempotency_key` in `tms_operations` stops a second booking |
| Pincode not served | Checked with the pincode endpoint before the address is written |

Endpoints and responses: [TMS API contract](docs/tms_api_contract.md).

## Data model

The TMS is the source of truth. MongoDB holds our copy, the chats and the record of what we did. Collections are linked by `awb` and `conversation_id`.

```mermaid
erDiagram
    shipments ||--o{ ndr_events : "awb"
    shipments ||--o{ conversations : "awb"
    shipments ||--o{ shipment_timeline : "awb"
    shipments ||--o{ tms_operations : "awb"
    conversations ||--o{ messages : "conversation_id"
    conversations ||--o| agent_states : "conversation_id"
    conversations ||--o{ reminders : "conversation_id"

    shipments {
        string awb UK
        string brand_id
        string status
        string reason_code
        string payment_mode
        bool opted_out
        string customer_key "hash of the phone number"
    }
    ndr_events {
        string ndr_event_id UK
        string awb
        string reason_code
        int attempt_no
        string tms_status
    }
    conversations {
        string conversation_id UK
        string awb
        string language
        string status
        string turn_status
        bool human_takeover
    }
    messages {
        string conversation_id
        string role
        string content
        int sequence
    }
    tms_operations {
        string idempotency_key UK
        string awb
        string operation_type
        string status
        bool reconciled
    }
    shipment_timeline {
        string awb
        string stage
        object metadata "masked"
    }
    reminders {
        string conversation_id
        date due_at
        string status
    }
```

- `agent_states` keeps the agent's memory of a chat: language, details collected and the action waiting for a yes.
- `opt_outs` stores customer-wide STOPs, as a phone hash or an AWB. `brands` stores tone, allowed actions and languages.
- Timeline stages: `ndr_received`, `contacted`, `extracted`, `op_attempted`, `verified`, `closed`.
- Stored NDR records have the name, phone and street address masked. Chat messages are stored as written, because the desk needs to read them.
- `outcomes`, `audit_logs` and `eval_results` have indexes but are not used yet.

## Trade-offs

| Decision | Gain | Cost |
|---|---|---|
| Python makes every TMS change | A wrong AI answer cannot book, cancel or promise anything on its own | More rules to write and maintain |
| Read back and wait for a yes | No wrong reschedules | One more message per rescue |
| Fixed rules for STOP and other clear phrases | STOP works even when OpenAI is down | New phrases must be added by hand |
| One API process | Simple locks and one exact rate limiter | Cannot scale out until both move to Redis |
| Polling, not webhooks | The TMS team says webhooks drop events | New NDRs arrive minutes later |
| Local copy of NDRs | Fast console, few TMS calls | Can be out of date until the next sync, so the TMS is checked before the first message |
| Web chat, not WhatsApp | Testable by anyone, no approval needed | Real customers are not reached yet |
| gpt-4o-mini | About ₹0.02 per conversation in our evaluation | Sometimes mislabels a message, so rules back it up |
| One shared API key | Judges can open everything | No user logins and no private chat links |

What we would change first for production: user logins and signed chat links, a Redis lock and rate limiter, and a real WhatsApp channel. See [Known limitations](README.md#known-limitations).

## Project Folder Structure

```
.
├── backend/
│   ├── app/
│   │   ├── main.py             # FastAPI app
│   │   ├── agent/              # LangGraph graph, nodes, prompts, safety rules
│   │   ├── api/
│   │   │   └── routes/         # chat, conversations, eval_hooks, health, ops, shipments
│   │   ├── core/               # settings, logging, API key check, errors
│   │   ├── database/
│   │   │   └── models/         # shipment, ndr_event, conversation, message, tms_operation, ...
│   │   ├── integrations/
│   │   │   └── tms/            # client, rate_limiter, retry
│   │   ├── services/           # chat, resolution, operations, opt_outs, timeline
│   │   └── workers/            # celery_app, poller, reminders, voice_fallback
│   ├── tests/                  # pytest suite
│   └── Dockerfile
├── frontend/
│   ├── src/
│   │   ├── components/         # layout, shipment table, charts, status
│   │   ├── lib/                # API client, formatting, polling
│   │   └── pages/              # dashboard, shipments, conversations, chat, settings
│   ├── vercel.json             # sends every path to index.html
│   └── Dockerfile
├── datasets/
│   ├── raw/                    # supplied data (.jsonl files are not in Git)
│   └── analysis/               # statistics without personal data
├── evaluation/                 # test conversations, runner, results
├── docs/                       # discovery note, TMS contract, evaluation reports
├── scripts/                    # smoke test, dataset analysis
├── .github/workflows/ci.yml    # tests and build on GitHub
├── docker-compose.yml          # MongoDB, Redis, backend, worker, frontend
├── .env.example
├── ARCHITECTURE.md
└── README.md
```

## Modules (`backend/app/`)

| Folder | Role |
|---|---|
| `agent/` | Prompts, graph, nodes, safety rules |
| `api/routes/` | Chat, operations, shipments, grading hooks, health |
| `services/chat.py` | Turns, first message, takeover, recovery after a restart |
| `services/resolution.py` | TMS writes and recovery of lost responses |
| `services/operations.py` | NDR sync and metrics |
| `services/opt_outs.py` | Customer-wide STOP |
| `services/timeline.py` | Shipment history with masked details |
| `integrations/tms/` | HTTP client, rate limiter, retries |
| `workers/` | Polling, one reminder per conversation, voice fallback |
