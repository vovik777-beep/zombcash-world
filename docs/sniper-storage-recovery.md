# ZombieCash Sniper: storage recovery and retention

## Incident (2026-12-28)
PostgreSQL rejected SQL connections; server logs repeatedly reported no space left while creating WAL. A full project restart was accepted, but WAL errors continued after startup. The management API's ACTIVE_HEALTHY flag alone is not proof of SQL health. Initially no database rows could be deleted. The owner subsequently increased the physical disk to 8 GB at $0 incremental monthly disk cost and authorized clearing only token_trades. The Infrastructure history for Dec 21–28 displayed Disk 99%, Database 418.9 MB, WAL 128 MB, System 1.4 GB; current connection telemetry was unavailable. Treat these as dashboard history, not a successful live SQL measurement. System space is controlled by Supabase.

Logs in the preceding 24h included 757 query timeouts, including the market ingest paths and the legacy First Launch hot-path DELETE. The repository showed a scheduled first-buy expiry limit of 128 rows per 5 min (1,536/hour), and the API's database circuit was deliberately disabled. This is evidence of insufficient backpressure and retention capacity, not proof of which relation consumed the last disk blocks: SQL was unavailable.

## Confirmed live diagnosis and recovery (2026-12-28)
- SQL initially failed from disk exhaustion; after expansion/restart, SQL showed 406 MiB of DB relations and ~1 GiB of allocated WAL (Micro settings: min_wal_size 1 GiB, max_wal_size 4 GiB, no replication slots). Historical system footprint ~1.4 GB. Allocated WAL is normal and is not itself evidence of an active replication leak.
- Largest ephemeral relations: discovery candidates ~95 MiB, token trades ~89 MiB, GMGN events ~63.5 MiB. In the previous 48h the trade cleanup failed 210 times, metrics refresh failed 250 times, and some successful jobs ran >3 minutes. Legacy first-buy capture performed expiry DELETE on the ingestion path. Jobs were overlapping/queuing and too slow relative to ingestion.
- FadeHost stopped; confirmed no inbound FK, inheritance, truncate trigger on token_trades; only that table was truncated with RESTRICT and short lock timeout. DB fell to ~317 MiB; table to 64 KiB. Default read-only subsequently returned off. Financial and wallet records preserved.
- Old Free thresholds are not compatible with the Micro WAL baseline. Set DB 1 GiB, market 512 MiB, WAL 3 GiB and DB+WAL 4 GiB. These are conservative logical guardrails for this 8 GB project, not physical disk telemetry.

## Recovery (only after SQL is accepting connections)
1. Keep new candidate ingestion stopped and preserve existing live order/position/wallet execution gates. Do not reset the project, remove WAL files, drop replication slots, or restore an unverified backup.
2. Verify the project identity, actual SQL health, read-write state and platform Disk usage. A successful project restart alone is not sufficient. Free disks have a fixed 2 GB filesystem; once it cannot start, a remote SQL cleanup cannot run. See Supabase's Disk Size docs: https://supabase.com/docs/guides/platform/database-size
3. Inspect logical relation sizes and dead tuples, existing retention jobs, foreign keys and dependencies before any change:

```sql
select now(), pg_database_size(current_database()), current_setting('transaction_read_only');
select schemaname, relname, pg_total_relation_size(relid) as total_bytes,
       n_live_tup, n_dead_tup, last_autovacuum
from pg_stat_user_tables
order by total_bytes desc limit 25;
select jobid, jobname, schedule, active, command
from cron.job where jobname like 'sniper-%';
select jobid, status, start_time, end_time, left(return_message,200)
from cron.job_run_details
order by start_time desc limit 30;
select conname, conrelid::regclass as referencing, confrelid::regclass as referenced
from pg_constraint
where contype='f' and confrelid='sniper.token_trades'::regclass;
select slot_name, active, restart_lsn, confirmed_flush_lsn
from pg_replication_slots;
```

4. If the market tape is the oversized transient relation and the owner approves discarding it, verify no mandatory financial dependents and quiesce its producers. Prefer a short-lock-timeout, separately committed `TRUNCATE TABLE sniper.token_trades` (no CASCADE, no RESTART IDENTITY). Never truncate positions, orders, fills, wallet balances/signatures, rent reclaim or user settings. Do not issue a broad multi-million-row DELETE or VACUUM FULL on a space-starved instance. Inspect measured disk usage again after checkpoint/recovery; ordinary VACUUM reuses space, it may not return all blocks to the filesystem.
5. Inspect current First Launch capture/prune definitions and the cron schema; apply the new migration only after confirming the actual live schema and sufficient free disk. Test the new RPC as service role, ensure anon cannot execute it, inspect jobs and their results, verify old cutoff rows decrease. If a named job already exists under an alias, remove the duplicate only after identifying it. Keep the bot quiesced until verified.
6. Deploy runtime with tests green. Check non-financial pressure guard, two successful hard-outage recovery probes, Live readiness/exit and order reconciliation; do NOT auto-enable live or submit a test order. The open order state must still reconcile with the chain before working.

## Prevent recurrence
- Move exact legacy First Launch hot-path DELETE to the independent cron if still present. Unexpected function bodies abort the migration rather than partially rewriting them.
- First Launch: 1,024 rows/minute vs 128/5 minutes. Trade: 2,000/minute independent cron plus existing bounded runtime catch-up protected by advisory lock. Launches/discovery: more frequent bounded jobs. Pre-Launch: bounded stale marking and 24h expiry; expired claims already cascade from their inbox parent. Cleanup never touches financial records. All normal TTLs remain unchanged.
- Limit our own completed cron-run history to 48h. Tune autovacuum for First Launch. Recheck actual throughput and backlog after 24h.
- Read-only logical-size RPC once per minute checks DB >= 1 GiB, combined transient tables (including GMGN) >= 512 MiB, WAL >= 3 GiB, or database + WAL >= 4 GiB. This leaves room on the approved 8 GB physical disk for system overhead. WAL metadata may be null; logical checks still work. Under pressure new candidate writes stop while protected position marks/ticks and SELL/order/wallet paths remain available. Allocated table space may require separate maintenance if ordinary VACUUM does not release the files. No automatic destructive truncation.
- GMGN expiry runs every 5 minutes (1,000/batch); existing metrics refresh and runtime ephemeral jobs now have short statement and lock deadlines. All existing TTLs and order safety remain unchanged.
- Definite database shutdown, disk_full, read_only, or connection refusal opens the existing shared circuit with exponential cooldown, two successful probes and gradual dispatch. Ordinary statement timeouts, rate limits, deadlocks and application rejections do not trigger the global circuit, so they do not unnecessarily block a SELL. No ambiguous mutation replay.
- Important remaining layer: the SQL health RPC includes an aggregate WAL-size estimate when permitted, but does not measure all system files or every database. At restored project, monitor **physical** Disk usage and WAL/replication slots via the Supabase project observability dashboard (set operational warning at 65–70%, critical at 80%). Validate the project metric names against the documented Supabase Metrics API before wiring an automated external disk-pressure alert; do not assume a metric name, disclose keys or add paid infrastructure. https://supabase.com/docs/guides/observability/metrics
- The old wallet upsert reconciliation trigger and Discovery upsert appeared among timed-out requests. Audit their query plans on the healthy database separately; never remove financial reconciliation or execution safety to reduce load.

## Acceptance before merge/deploy
Local Python compile and targeted transport/static migration tests are useful but not a SQL integration test. Apply and check the migration in a healthy environment, review actual schedules and physical disk headroom, then merge/deploy. The one-time authorized cleanup completed before this migration; verify migration and subsequent job results separately.
