# ADR 002: Two-Layer Idempotency and Non-Destructive Conflict Preservation

- **Status:** Accepted
- **Date:** 2026-11-26

## Context

Field gateways routinely retry timed-out HTTP requests, and faulty sensors can transmit conflicting measurements for an already-recorded timestamp. Storing an `idempotency_key` unique index directly on `observations` breaks multi-metric payloads (the second row in a payload fails the unique constraint) and provides no place to store the original HTTP response for replay. Overwriting or flagging an existing valid observation on a natural-key collision destroys evidence and corrupts downstream weekly scores.

## Decision

1. **Request-level idempotency (`ingest_requests`):**
   - Separate HTTP retry deduplication into `ingest_requests`, keyed by `UNIQUE (client_id, idempotency_key)`.
   - Compute `request_hash` as the SHA-256 digest of the canonicalized payload (UTC-normalized `observed_at` and readings sorted by `metric`) so equivalent representations (`Z` vs. `+00:00`) do not cause false `409` errors.
   - Execute inside a single database transaction: `INSERT INTO ingest_requests ... ON CONFLICT (client_id, idempotency_key) DO NOTHING RETURNING id`. Parallel duplicate requests block on the unique index until the first transaction commits, then replay the stored status/body (`X-Idempotent-Replay: true`) on matching hash or return `409 Conflict` on payload mismatch.
2. **Natural-key dispute preservation (`observation_conflicts`):**
   - When a **new** `Idempotency-Key` collides on `(site_id, source, metric, device_id, observed_at)`:
     - If `incoming.value == existing.value`, record `NOOP_DUPLICATE` (returning `200 OK` if all readings in the request are no-ops).
     - If `incoming.value != existing.value`, leave the original `observations` row untouched and insert the rival reading into `observation_conflicts` (`CONFLICT_RECORDED`).
3. **Prototype API key verification:** Map `X-API-Key` tokens to `client_id` via `API_KEYS_JSON` and verify using `hmac.compare_digest` over UTF-8 bytes without logging raw keys.

## Consequences

- **Positive:** Multi-metric payloads are atomic, parallel retries are race-safe without distributed locks, bad sensor packets are flagged (`OUT_OF_RANGE`, `STALE_INGEST`) rather than silently dropped, and original observations are never overwritten by conflicting packets.
- **Negative:** Every accepted `/readings` request writes one audit row to `ingest_requests`, requiring periodic retention pruning in a high-throughput production deployment.