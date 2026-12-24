# Dellivery TMS client

**Status: built, and checked against the live sandbox** (last on 2026-12-24). All three reads and all five writes work. Evidence and open questions: [tms_api_discovery.md](../../../../docs/tms_api_discovery.md). Request and response shapes: [tms_api_contract.md](../../../../docs/tms_api_contract.md). Do not add an endpoint that is not in the contract.

| File | Purpose |
|---|---|
| `client.py` | `TMSClient`: endpoint methods, authentication, typed errors |
| `rate_limiter.py` | One limiter per API key, shared by all clients in the process |
| `retry.py` | Limited retries with exponential backoff and jitter |

## Methods

| Method | Endpoint |
|---|---|
| `fetch_ndr_events`, `fetch_all_open_ndr_events` | `GET /v1/ndr` |
| `get_shipment` | `GET /v1/shipments/{awb}` |
| `check_pincode` | `GET /v1/pincodes/{pincode}` |
| `schedule_reattempt` | `POST /v1/shipments/{awb}/reattempt` |
| `update_address` | `POST /v1/shipments/{awb}/address` |
| `switch_to_prepaid` | `POST /v1/shipments/{awb}/payment-mode` |
| `mark_rto` | `POST /v1/shipments/{awb}/rto` |
| `opt_out` | `POST /v1/shipments/{awb}/opt-out` |

Every method accepts `api_key`, which replaces the configured key for that call only.

## Behaviour

- **Rate limit:** 28 requests a minute per key by default and never more than 29, as the TMS allows 30. Retries count too. A `429` with `Retry-After` pauses that key. The limit is per process, so API and worker processes each have their own.
- **Retries:** `429`, `5xx`, timeouts and network errors, up to `TMS_MAX_RETRIES` (3).
- **Idempotency:** every write needs an `idempotency_key` and is refused without one. Retries send the same key.
- **Privacy:** API keys, headers and request bodies are never logged.

The client only sends requests. `app/services/resolution.py` checks dates and pincodes, creates the idempotency keys, saves each write in `tms_operations`, and reads the shipment back when a result is unclear. Use it for writes instead of calling the client directly.

## Errors

| Error | When |
|---|---|
| `TMSConfigurationError` | No base URL, or an empty or invalid key |
| `TMSAuthenticationError` | `401`, `403` |
| `TMSNotFoundError` | `404` |
| `TMSValidationError` | `400`, `422`, or a response that cannot be read |
| `TMSRateLimitError` | `429`, after retries |
| `TMSServerError` | `5xx`, after retries |
| `TMSTimeoutError`, `TMSNetworkError` | No response, after retries |

## Tests

```powershell
backend\.venv\Scripts\pytest.exe -q backend\tests
```

The tests use a simulated TMS and need no key.
