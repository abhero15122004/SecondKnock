# Dellivery TMS Integration (`app/integrations/tms`)

## Day 1 Status
Only the **safe HTTPX client foundation** (`client.py`) is implemented:
- Configurable `base_url`, `timeout_seconds`, `connect_timeout_seconds`, `auth_header_name`, and `auth_scheme`
- Lazy reusable `httpx.AsyncClient` lifecycle (`__aenter__` / `__aexit__` / `close()`)
- Centralized `request()` + `_parse_response()` with typed exceptions:
  - `TMSConfigurationError`
  - `TMSAuthenticationError` (401/403)
  - `TMSRateLimitError` (429)
  - `TMSValidationError` (400/422)
  - `TMSServerError` (5xx)
  - `TMSTimeoutError` / `TMSNetworkError`
- Safe logging (never logs `api_key`, headers, or customer PII)

No domain endpoint methods are implemented in Day 1 yet; the active sandbox contract (`https://d2fx6o52qv8n2b.cloudfront.net/`, `Authorization: Bearer <key>`, and all 11 endpoints) is now documented in `docs/tms_api_discovery.md`.

## Day 3 Implementation Plan
Using the verified contract in `docs/tms_api_discovery.md`:
1. Provision a sandbox key via `POST /v1/sandbox/tenants` and set `TMS_BASE_URL` + `TMS_API_KEY` in `.env`.
2. Add rate-limiting (token bucket honoring 30 req/min per key, respecting `429` + `Retry-After`) and exponential backoff with jitter for flaky `5xx` errors.
3. Implement verified typed methods (with `Idempotency-Key` persisted in `tms_operations` before mutating calls):
   - `GET /v1/ndr` (paginated polling, `next_page` null at end)
   - `GET /v1/shipments/{awb}`
   - `GET /v1/pincodes/{pincode}`
   - `POST /v1/shipments/{awb}/reattempt` (today..+3 days IST, no Sunday)
   - `POST /v1/shipments/{awb}/address`
   - `POST /v1/shipments/{awb}/payment-mode` (`{"mode": "prepaid"}`)
   - `POST /v1/shipments/{awb}/rto`
   - `POST /v1/shipments/{awb}/opt-out`
