# Database Design (Provisional)

Status: **PROVISIONAL FOUNDATION.** No indexes are locked yet; final field names and constraints will be confirmed after inspecting the TMS sandbox API contract and pilot datasets.

## Collections (11)

| Collection | Purpose | Provisional Model |
|---|---|---|
| `brands` | Brand configuration and policy guardrails (e.g. no discounts/refunds) | `BrandDocument` |
| `shipments` | Tracked shipment state, payment mode, and opt-out flag | `ShipmentDocument` |
| `ndr_events` | Raw NDR events ingested from polling / webhooks | `NdrEventDocument` |
| `conversations` | Customer conversation lifecycle, language, human takeover, opt-out | `ConversationDocument` |
| `messages` | Ordered chat transcript across customer, assistant, operator, system | `MessageDocument` |
| `agent_states` | LangGraph workflow state snapshots/checkpoints | `AgentStateDocument` |
| `outcomes` | Final resolution outcome linked to conversation and shipment | `OutcomeDocument` |
| `tms_operations` | Outbound TMS write log with `Idempotency-Key` and retry state | `TmsOperationDocument` |
| `reminders` | Single follow-up reminder tracking for non-responders | `ReminderDocument` |
| `audit_logs` | Immutable operational/security audit trail | `AuditLogDocument` |
| `eval_results` | Per-sample outputs and metrics from the 300-conversation eval harness | `EvalResultDocument` |

## Index Initialization

`app/database/mongodb.py` exposes `ensure_indexes(database)`, invoked during startup once MongoDB is reachable. It currently logs a notice and creates no indexes to avoid locking in unverified field names.

## Security Note
- MongoDB connection strings and credentials are loaded solely from `MONGODB_URI` in environment configuration.
- Before persisting raw LLM payloads or traces, enforce PII redaction rules (no customer phone numbers or street addresses in third-party AI logs).
