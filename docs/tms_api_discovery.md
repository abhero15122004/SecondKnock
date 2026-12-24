# Dellivery TMS API Discovery

**First inspected:** 2026-12-21. **Last checked live:** 2026-12-24.
**Sandbox:** `https://d2fx6o52qv8n2b.cloudfront.net` (documentation at `/`)

**Status: the client is built, and every endpoint it uses works against the live sandbox.** Request and response shapes and error rules are in [tms_api_contract.md](tms_api_contract.md). This page records what is built and how we know it works.

The older address in the pilot `README.md` (`d1koyi9gmfyw6w.cloudfront.net`) does not resolve.

## Endpoints the client uses

The methods are in `backend/app/integrations/tms/client.py`.

| Capability | Endpoint | Method | Checked live |
|---|---|---|---|
| List NDR events | `GET /v1/ndr` | `fetch_ndr_events`, `fetch_all_open_ndr_events` | Yes, by page and by `awb` |
| Get a shipment | `GET /v1/shipments/{awb}` | `get_shipment` | Yes |
| Check a pincode | `GET /v1/pincodes/{pincode}` | `check_pincode` | Yes |
| Schedule a re-attempt | `POST /v1/shipments/{awb}/reattempt` | `schedule_reattempt` | Yes, `REATTEMPT_SCHEDULED` |
| Update the address | `POST /v1/shipments/{awb}/address` | `update_address` | Yes, `ADDRESS_UPDATED` |
| Switch to prepaid | `POST /v1/shipments/{awb}/payment-mode` | `switch_to_prepaid` | Yes, `PAYMENT_LINK_SENT` |
| Return to origin | `POST /v1/shipments/{awb}/rto` | `mark_rto` | Yes, `RTO_CONFIRMED` |
| Opt the customer out | `POST /v1/shipments/{awb}/opt-out` | `opt_out` | Yes, `CUSTOMER_OPTED_OUT` |

**How the writes were checked:** our app made them on 2026-12-23. On 2026-12-24 we read the same shipments back from the sandbox, and their timelines show the events above.

## Endpoints the client does not use

| Endpoint | Why |
|---|---|
| `POST /v1/sandbox/tenants` | Run once by hand to get a key |
| `POST /v1/sandbox/ndr` | Only `scripts/smoke_day4.py` calls it, to create test shipments |
| `POST /v1/webhooks` | Not built. The TMS team said webhooks drop events, so we poll |

## Still unknown

- The exact response when an `Idempotency-Key` is used again.
- The exact response bodies of the writes. We confirm a write through its status code or the shipment.
- The body of a `429` response, and how the TMS reports a rejected write (`400`, `409` or `422`).
- `/openapi.json` gives no specification: `401` without a key, `404` with one.

Automated tests cover these cases with a simulated TMS, not the live one.
