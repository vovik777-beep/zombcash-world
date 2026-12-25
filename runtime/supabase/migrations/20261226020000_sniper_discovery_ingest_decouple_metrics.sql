-- Keep Discovery ingestion independent from periodic shadow-metric aggregation.
-- Preserve the existing one-minute refresh cadence; do not change any eligibility predicates.
BEGIN;
SET LOCAL lock_timeout='2s';
SET LOCAL statement_timeout='15s';

CREATE OR REPLACE FUNCTION public.sniper_discovery_ingest_batch(p_rows jsonb)
RETURNS integer
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = public, sniper, pg_temp
AS $function$
BEGIN
  -- Ingest only. Metric aggregation runs independently on its own schedule.
  RETURN public.sniper_discovery_upsert_batch(p_rows);
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_discovery_ingest_batch(jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_discovery_ingest_batch(jsonb) TO service_role;

CREATE OR REPLACE FUNCTION public.sniper_discovery_metrics_refresh_job()
RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = ''
AS $function$
DECLARE
  v_count integer := 0;
BEGIN
  -- Prevent overlapping scheduled/manual refreshes without serializing ingest.
  IF NOT pg_catalog.pg_try_advisory_xact_lock(83204926::bigint) THEN
    RETURN 0;
  END IF;

  v_count := public.sniper_discovery_refresh_metrics();

  UPDATE public.sniper_discovery_state
     SET last_metrics_refresh_at = pg_catalog.clock_timestamp(),
         updated_at = pg_catalog.clock_timestamp()
   WHERE state_key = 'metrics';

  RETURN v_count;
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_discovery_metrics_refresh_job() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_discovery_metrics_refresh_job() TO service_role;

SELECT cron.unschedule(jobid)
FROM cron.job
WHERE jobname = 'sniper-discovery-metrics-refresh';

SELECT cron.schedule(
  'sniper-discovery-metrics-refresh',
  '* * * * *',
  'select public.sniper_discovery_metrics_refresh_job();'
);
COMMIT;
