# Dellivery TMS API Discovery

**Date:** 2026-12-21  
**Verified Sandbox Base URL:** `https://d2fx6o52qv8n2b.cloudfront.net`  
**Documentation Entry Point:** `https://d2fx6o52qv8n2b.cloudfront.net/` (`HTTP 200 OK`)  
**Note:** The legacy URL in the pilot `README.md` (`d1koyi9gmfyw6w.cloudfront.net`) failed DNS resolution (`NXDOMAIN`); the active sandbox URL above was verified live.

---

## 1. Authentication, Rate Limits & Reliability (Verified)

- **Authentication:** `Authorization: Bearer <key>`
- **Tenant / Key Provisioning:** `POST /v1/sandbox/tenants` with body `{"name": "<tenant_name>"}`
- **Rate Limit:** **30 requests per minute per key** → returns HTTP `429` with `Retry-After` header.
- **Reliability:** Sandbox is intentionally flaky and returns intermittent `5xx` errors; callers should retry `5xx` responses.
- **Idempotency:** All write (`POST`) endpoints accept an `Idempotency-Key` header.
- **Re-attempt Date Rule:** `date` (`YYYY-MM-DD`) must be **today to 3 days ahead (IST)**, **not Sunday**.

---

## 2. Verified Endpoint Inventory

| Capability | Method | Exact Path | Auth Required | Query / Request Body | Pagination / Notes |
|---|---|---|---|---|---|
| Sandbox tenant creation | `POST` | `/v1/sandbox/tenants` | No (key issuance) | `{"name"}` | Issues sandbox API key |
| List NDR events | `GET` | `/v1/ndr` | `Bearer <key>` | `?status=open\|closed&page=1&per_page=50` or `?awb=<awb>` | Paginated; `next_page` is `null` at the end |
| Get shipment | `GET` | `/v1/shipments/{awb}` | `Bearer <key>` | Path param `awb` | Returns shipment, status, and timeline |
| Schedule reattempt | `POST` | `/v1/shipments/{awb}/reattempt` | `Bearer <key>` | `{"date":"YYYY-MM-DD","slot":"morning\|afternoon\|evening","note"}` | Accepts `Idempotency-Key`; today..+3 days (IST), no Sunday |
| Update address | `POST` | `/v1/shipments/{awb}/address` | `Bearer <key>` | `{"line1","landmark","city","pincode"}` | Accepts `Idempotency-Key`; check pincode first |
| Switch COD to prepaid | `POST` | `/v1/shipments/{awb}/payment-mode` | `Bearer <key>` | `{"mode":"prepaid"}` | Accepts `Idempotency-Key` |
| Mark RTO | `POST` | `/v1/shipments/{awb}/rto` | `Bearer <key>` | `{"reason"}` | Accepts `Idempotency-Key` |
| Customer opt-out (`STOP`) | `POST` | `/v1/shipments/{awb}/opt-out` | `Bearer <key>` | `{}` | Accepts `Idempotency-Key` |
| Pincode serviceability | `GET` | `/v1/pincodes/{pincode}` | `Bearer <key>` | Path param `pincode` | Checks serviceability before address update |
| Register webhook | `POST` | `/v1/webhooks` | `Bearer <key>` | `{"url"}` | Receives `ndr.created` events |
| Seed test NDR (sandbox) | `POST` | `/v1/sandbox/ndr` | `Bearer <key>` | `{"reason_code","language","customer_name"}` | Creates a fresh NDR for testing |

---

## 3. Details Still Requiring Live Tenant Key Verification

`/openapi.json` returned `HTTP 401` without a tenant key, and no tenant was created during Day 1 setup. Once a key is provisioned in `.env`, Day 3 should record:
1. Exact JSON response shapes for `POST /v1/sandbox/tenants`, `GET /v1/ndr`, `GET /v1/shipments/{awb}`, and `GET /v1/pincodes/{pincode}`.
2. Exact HTTP status codes (`200` vs `201` vs `409`) and error payload schemas (`400`/`422`/`429`/`5xx`).
3. Whether `Idempotency-Key` replays return the original `200`/`201` response or `409`.
