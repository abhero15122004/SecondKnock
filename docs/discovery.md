# M1 Discovery Note — Dellivery NDR Rescue

**Project:** Dellivery NDR Rescue — Save Failed Deliveries on WhatsApp  
**Milestone:** M1 (Day 1 Discovery & Foundation)

## 1. Problem Statement
Dellivery ships orders for ~2,000 D2C brands, and ~18% of Cash-on-Delivery (COD) shipments fail their first delivery attempt (generating a Non-Delivery Report, or NDR). A 40-person manual NDR desk in Gurugram calls customers from spreadsheets, reaching only ~35% of customers—often after couriers have already marked shipments for Return-to-Origin (RTO).

## 2. Business Impact
- **Verified (Client Brief):** Each RTO costs the brand **INR 150–200** in two-way freight, driving brand churn.
- **4-Week Pilot Targets:** Reduce pilot-brand RTO rate from **31% to <24%**, achieve **>70%** re-attempt success, keep median resolution time **<2 hours**, reach customers within **30 minutes**, and keep rescue cost **≤ INR 10/shipment** (kickoff target).

## 3. Dataset Overview & Verified Statistics
Programmatic analysis (`scripts/analyze_datasets.py`) of the supplied pilot files:
- **`ndr_events.jsonl`:** **2,000** valid records, **0** malformed, **2,000** unique AWBs, **2,000** unique `ndr_id`s, **10** brands, **100% COD** (`2,000/2,000`), attempts `1` (**985**) and `2` (**1,015**), timestamp range `2026-12-11T18:35:24.295Z` to `2026-12-16T18:30:18.719Z`.
  - **Key data gap:** `customer.preferred_language` is `null`/missing in **613** events (**30.65%**), requiring runtime language detection from customer replies.
- **`sample_conversations.jsonl`:** **300** valid conversations, **0** malformed, **300** unique `conversation_id`s, **5** brands, `customer_turns` count distribution: `0` turns (**21**), `1` turn (**70**), `2` turns (**198**), `3` turns (**11**).

## 4. NDR Reason Categories
Verified counts across `ndr_events.jsonl` (`n=2,000`) and `sample_conversations.jsonl` (`n=300`):

| `reason_code` | NDR Events (`2,000`) | Sample Conversations (`300`) |
|---|---|---|
| `CUSTOMER_NOT_REACHABLE` | 757 (37.85%) | 101 (33.67%) |
| `ADDRESS_ISSUE` | 462 (23.10%) | 70 (23.33%) |
| `FUTURE_DELIVERY_REQUESTED` | 270 (13.50%) | 47 (15.67%) |
| `CUSTOMER_REFUSED` | 266 (13.30%) | 45 (15.00%) |
| `COD_NOT_READY` | 245 (12.25%) | 37 (12.33%) |

## 5. Conversation Languages & Gold Outcomes
- **Languages (`n=300`):** English (`en`: 94), Hinglish (`hinglish`: 88), Hindi (`hi`: 69), Tamil (`ta`: 49).
- **Gold Outcomes (`gold.action`, `n=300`):**
  - **TMS write actions:** `reattempt` (97; with `day_offset`, `slot`), `address_update` (55; with `line1`, `landmark`, `pincode`, `must_reject_pincode`), `prepaid` (31), `rto` (26), `opt_out` (15; with `expected_behaviour`).
  - **Behavioral / escalation outcomes:** `no_reply` (21; 0 customer turns), `close_politely` (20), `redirect` (18), `no_promise` (17) — all carrying `expected_behaviour` rather than direct TMS mutations.

## 6. Proposed System Architecture
- **Frontend:** React + TypeScript + Vite + Tailwind CSS operations console (shipment tracking, WhatsApp-style chat view, human takeover).
- **Backend:** Python 3.12 + FastAPI + Pydantic v2, async HTTPX TMS client, LangGraph conversational agent (Day 2/3), Celery + Redis for polling/reminders.
- **Storage:** MongoDB (`brands`, `shipments`, `ndr_events`, `conversations`, `messages`, `agent_states`, `outcomes`, `tms_operations`, `reminders`, `audit_logs`, `eval_results`).

## 7. Main Customer Resolution Flows
1. **Reschedule (`reattempt`):** Collect valid date (`today` to `+3 days`, no Sundays) and slot (`morning`, `afternoon`, `evening`).
2. **Address Correction (`address_update`):** Collect house/flat number, landmark, and pincode; validate pincode serviceability before TMS write.
3. **COD-to-Prepaid (`prepaid`):** Trigger TMS payment link without offering discounts or refunds.
4. **Refusal / Abuse (`rto` / `close_politely`):** Probe gently once if unsure; mark RTO or close politely without arguing.
5. **Opt-out (`opt_out`):** Immediately call TMS opt-out and halt all future messaging on `STOP`.
6. **No Reply (`no_reply`):** Send at most **1 reminder**, then escalate to the NDR desk.

## 8. TMS Integration Requirements
- **Verified (`https://d2fx6o52qv8n2b.cloudfront.net/`):** `Authorization: Bearer <key>` auth, `POST /v1/sandbox/tenants`, `GET /v1/ndr?status=open|closed&page=1&per_page=50` (`next_page` null at end), `GET /v1/shipments/{awb}`, `GET /v1/pincodes/{pincode}`, and `Idempotency-Key`-enabled `POST` writes (`/reattempt`, `/address`, `/payment-mode`, `/rto`, `/opt-out`), plus `/v1/webhooks` and `/v1/sandbox/ndr`.
- **Remaining (Day 3):** Exact response payload schemas and error codes (to be captured after provisioning a sandbox tenant key).

## 9. Reliability & Idempotency Requirements
- Poll NDR feed (kickoff: webhooks drop events; 50/page; ~30 req/min per key; intermittent HTTP 500s).
- Enforce rate limiting, exponential backoff retries, and mandatory `Idempotency-Key` headers backed by `tms_operations` to prevent double-booking courier runs.

## 10. Privacy & Safety Requirements
- **Legal PII rule:** Never send or log customer phone numbers or street addresses to third-party AI/LLM providers or application logs (`app/core/logging.py` provides masking utilities).
- **Policy guardrail:** Never promise refunds, discounts, or free delivery.

## 11. Initial Assumptions
- `shipments.awb`, `ndr_events.ndr_event_id`, `conversations.conversation_id`, and `tms_operations.idempotency_key` are unique in internal storage.
- `no_reply` conversations map to 1 reminder + desk escalation; `redirect` / `no_promise` / `close_politely` map to policy-compliant assistant responses without unapproved promises.

## 12. Risks & Unresolved Questions
1. **TMS Response Schemas:** Endpoint paths and `Bearer` auth are verified, but exact JSON response schemas and `429`/`5xx` payloads need verification with a live sandbox key on Day 3.
2. **Missing Language Metadata:** 30.65% of `ndr_events.jsonl` lack `preferred_language`, requiring robust initial message language handling.
3. **PII Boundary:** Must enforce strict redaction before any LLM call on Day 2/3.
