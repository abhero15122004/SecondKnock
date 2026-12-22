# TMS API Contract

Status: **Pending official sandbox documentation inspection.**

> Do **not** invent endpoint paths, request/response schemas, or authentication headers. Record only verified contract details here after reviewing the Dellivery TMS sandbox documentation page.

## Known Operational Notes (From Pilot Pack)
- Sandbox documentation URL is referenced in the workspace `README.md`.
- Polling feed is paginated (50 records per page mentioned in kickoff call).
- Rate limit mentioned in kickoff call: 30 requests/minute per API key.
- Intermittent HTTP 500 errors and slow responses occur; retries are required.
- Webhooks exist but reportedly drop events; polling is mandatory.
- Mutating requests support an `Idempotency-Key` header for deduplication.
- A pincode serviceability check exists and must be used before updating addresses.
- An opt-out action exists for customers who send `STOP`.

## To Document After Inspection
- [ ] Authentication scheme and header name
- [ ] Tenant/sandbox key provisioning flow
- [ ] NDR events polling endpoint, query params, pagination cursor, and response shape
- [ ] Pincode validation endpoint and response shape
- [ ] Reschedule / address update / prepaid link / RTO / opt-out endpoints & schemas
- [ ] Error code catalog and retryability rules
