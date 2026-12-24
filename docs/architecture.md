# Architecture

```
 Customer chat (/chat/:awb)      Operations console (/ops, /settings)
              \                        /
               v                      v
        FastAPI, one worker  <---->  MongoDB 7
          |            |
          |            +---- queue ----> Redis 7 ----> Celery worker (reminders, voice)
          v
   LangGraph agent ----> OpenAI (masked text only)
          |
          v
   Resolution service ----> Dellivery TMS (rate limit, retries, Idempotency-Key)
```

## One customer message

1. `POST /api/chat/{awb}/message` stores the message, cancels any waiting reminder and returns `202`.
2. A background turn takes the conversation's lock and reads every unanswered message.
3. STOP is detected with fixed rules, before any LLM call. It is confirmed once, then everything is muted.
4. Phone numbers, payment IDs, house numbers and streets are masked. OpenAI returns the intent and details.
5. Python, not the LLM, checks dates, pincodes, missing details and the brand's allowed actions.
6. The resolution service writes to the TMS at most once per request and reports success only when the TMS confirms it.
7. The reply passes a guard that blocks refund, discount and free-delivery promises.

## Modules (`backend/app/`)

| Folder | Role |
|---|---|
| `agent/` | Prompts, graph, nodes, safety rules |
| `api/routes/` | Chat, operations, shipments, grading hooks, health |
| `services/chat.py` | Turns, first message, takeover, recovery after a restart |
| `services/resolution.py` | Exactly-once TMS writes and reconciliation of lost responses |
| `services/operations.py` | NDR sync and metrics |
| `services/opt_outs.py` | Customer-wide STOP, stored as a phone hash |
| `services/timeline.py` | Append-only shipment history with masked details |
| `integrations/tms/` | HTTP client, rate limiter, retries |
| `workers/` | One reminder per conversation, then a voice fallback |

## Collections

`shipments`, `ndr_events`, `conversations`, `messages`, `agent_states`, `tms_operations` (unique `idempotency_key`), `reminders`, `opt_outs`, `shipment_timeline`, `outcomes`, `audit_logs`, `brands`.
