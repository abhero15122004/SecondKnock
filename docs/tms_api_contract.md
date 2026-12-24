# TMS API Contract

**Base URL:** `https://d2fx6o52qv8n2b.cloudfront.net` (documentation at `/`)
**Checked:** 2026-12-24, against the live documentation page, with read-only requests, and by reading back writes our app made on 2026-12-23.

> Do **not** invent endpoints, fields or headers. Each part below says how it was checked. The older address in the pilot pack (`d1koyi9gmfyw6w.cloudfront.net`) does not resolve.

## Rules for every request

| Topic | Contract |
|---|---|
| Authentication | `Authorization: Bearer <key>` |
| Getting a key | `POST /v1/sandbox/tenants` with `{"name"}`, no key needed |
| Rate limit | 30 requests per minute per key, then `429` with `Retry-After` |
| Reliability | Random `5xx` on any call, so retry them. A write can succeed although its response is lost |
| Idempotency | Every write accepts an `Idempotency-Key` header. Reuse the same key when retrying: the TMS team says it removes duplicates by this key, and does not without one |

## Endpoints (from the documentation page)

| Purpose | Request | Query or body |
|---|---|---|
| List NDR events | `GET /v1/ndr` | `?status=open\|closed&page=1&per_page=50`, or `?awb=` for one shipment |
| Get a shipment | `GET /v1/shipments/{awb}` | |
| Check a pincode | `GET /v1/pincodes/{pincode}` | |
| Schedule a re-attempt | `POST /v1/shipments/{awb}/reattempt` | `{"date":"YYYY-MM-DD","slot":"morning\|afternoon\|evening","note"}` |
| Update the address | `POST /v1/shipments/{awb}/address` | `{"line1","landmark","city","pincode"}` |
| Switch to prepaid | `POST /v1/shipments/{awb}/payment-mode` | `{"mode":"prepaid"}` |
| Return to origin | `POST /v1/shipments/{awb}/rto` | `{"reason"}` |
| Opt the customer out | `POST /v1/shipments/{awb}/opt-out` | `{}` |
| Register a webhook | `POST /v1/webhooks` | `{"url"}`, receives `ndr.created` |
| Create a test NDR | `POST /v1/sandbox/ndr` | `{"reason_code","language","customer_name"}` |

Re-attempt dates run from today to 3 days ahead (IST), never a Sunday.

## Responses (seen live)

**`GET /v1/ndr`** returns `200`. `next_page` is `null` on the last page.

```text
{ data: [ { ndr_id, awb, brand, reason_code, courier_remark, attempt_no, attempted_at, payment_mode, cod_amount,
            customer: { name, phone, preferred_language | null },
            address: { line1, city, pincode },
            items: [ { sku, name, qty } ] } ],
  page, per_page, total, next_page }
```

**`GET /v1/shipments/{awb}`** returns `200`. It has no customer block. `next_attempt` is `null` when nothing is booked, or `{ date, slot }`. `address` also has a `landmark` once the address was updated.

```text
{ awb, brand, status, payment_mode, cod_amount, address: { line1, city, pincode },
  next_attempt | null, opted_out, timeline: [ { at, event, detail } ] }
```

What each write changes in the shipment:

| Write | Timeline event | Other change seen |
|---|---|---|
| Re-attempt | `REATTEMPT_SCHEDULED` | `status` is `REATTEMPT_SCHEDULED`, `next_attempt` is set |
| Address | `ADDRESS_UPDATED` | `address` has a `landmark` |
| Prepaid | `PAYMENT_LINK_SENT` | `payment_mode` is `PREPAID_PENDING` |
| Return | `RTO_CONFIRMED` | `status` is `RTO_CONFIRMED` |
| Opt-out | `CUSTOMER_OPTED_OUT` | `opted_out` is `true` |

**`GET /v1/pincodes/{pincode}`** returns `200` even for a bad pincode, so read the body. `valid` only checks the format: `000000` is valid but not serviceable. **Decide on `serviceable`.**

```text
{ pincode, valid, serviceable }
```

## Errors

Error bodies look like `{"error": {"code", "message"}}`.

| Status | Checked | What our client does |
|---|---|---|
| `401` `UNAUTHORIZED` | Seen live | Stops. The key is missing or wrong |
| `404` `NOT_FOUND` | Seen live | Stops. An unknown AWB gives the message "No such route" |
| `5xx` | Seen live | Retries with backoff: reads, and writes that carry an `Idempotency-Key` |
| `429` | Documented | Waits for `Retry-After`, then retries |
| `400`, `422` | Not seen | Stops, as the request itself is wrong |

## Not verified

- Response bodies of the write endpoints.
- The exact response when an `Idempotency-Key` is used again.
- The webhook payload. We poll, because the kick-off call said webhooks drop events.

If a write is still unclear after its retries, our client marks it `UNKNOWN`. It counts as done only once `GET /v1/shipments/{awb}` shows the change, or a later retry succeeds.
