# Sniper batch ingestion: controlled rollout

This change replaces PR #221's stale-base runtime proposal with a new candidate based on main at e430d1d. No deployment or trading switches are changed by this PR.

## Operation
- Four primary trade sources enqueue normalized events in one process-local FIFO, max 512 waiting events. One consumer sends at most 16 events, with a target flush window of 200 ms from the oldest item. Queueing under DB contention can take longer. No cross-source deduplication is added.
- RPC inserts one event, evaluates Paper Engine on a new signature only, then proceeds to the next event. Conflict handling makes exact replay idempotent. Invalid input is reported per event; unexpected Paper errors abort the transaction. Received/evaluation times use the wall clock rather than one transaction timestamp.
- The existing single-event path is the default. A startup capability probe checks the empty-array RPC before enabling batching. Partial/ambiguous responses are retried as the same batch, at most four attempts, and recorded as unconfirmed if unresolved. No ambiguous single-event replay.
- The queue is in RAM, not durable storage. A hard crash or failed drain can lose pending trades; a timed-out commit can already have been applied. Backpressure cannot guarantee upstream websocket providers will retain all frames.
- Live order submission is not batched. SQL admission filters, slippage, order sizing, max positions, existing global gates, and default five-second Live BUY poll remain unchanged.

## Rollout (operator only)
1. Review and apply the new batch migration in a staging database first. Confirm PostgREST returns {"results":[]} for a service-role empty batch and denies access to anonymous/authenticated roles.
2. Run staging with representative traffic and compare Paper position transitions, ingress lag, trade counts, and CPU/DB lock latency with the direct writer. The Postgres integration test uses an instrumented Paper hook; production-equivalent Paper behavior must be validated in staging.
3. Only after successful staging, enable SNIPER_TRADE_BATCH_ENABLED=true in a controlled runtime rollout. Keep exactly one writer process and do not start another bot. Disable the flag to restore the direct path. The migration leaves the single RPC available.
4. Compare at least 30 minutes of before/after data. Inspect feed.tradeBatch: rpcAttempts, batchesCommitted, inserted, duplicates, ignored, rejected, unconfirmed, pending, peakPending, lastBatchAgeMs, maxBatchAgeMs, lastRpcMs. Alert on any unconfirmed/rejected events, sustained queue buildup, increased entry lag, DB lock waits or errors. Compare RPC reduction against actual trade count; Paper work still runs once per new signature.

## Tests
Runtime tests: pytest -q tests. Additional standalone PostgreSQL test: install pgserver and pglast (test-only), then run pytest -q tests/test_sniper_trade_batch_postgres.py. It uses actual SQL and the trade table with a test Paper hook to assert insertion order, replay, invalid inputs, transaction rollback and privileges without network connections.
