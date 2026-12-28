-- Bounded retention and early logical-size warning for the 8 GB Micro project.
-- Market data only. Never truncate, VACUUM FULL, or delete ledger rows here.
BEGIN;
SET LOCAL lock_timeout='2s';
SET LOCAL statement_timeout='15s';

-- The older migration could be absent in production: remove its exact
-- legacy hot-path prune if still present; leave the already-fixed RPC alone.
DO $patch$
DECLARE
  d text;
  a integer;
  b integer;
  block text;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_first_launch_buy_capture_batch(jsonb)'::regprocedure
  ) INTO d;
  a := pg_catalog.strpos(d,'DELETE FROM sniper.first_launch_buys f USING (');
  IF a > 0 THEN
    b := pg_catalog.strpos(pg_catalog.substr(d,a),'expired.mint=f.mint;');
    IF b=0 THEN RAISE EXCEPTION 'first_launch_prune_unexpected_body'; END IF;
    b := b + a + pg_catalog.length('expired.mint=f.mint;') - 2;
    block := pg_catalog.substr(d,a,b-a+1);
    IF pg_catalog.strpos(block,'received_at<clock_timestamp()-interval ''3 hours''')=0
       OR pg_catalog.strpos(block,'ORDER BY received_at LIMIT 128')=0 THEN
      RAISE EXCEPTION 'first_launch_prune_unexpected_body';
    END IF;
    EXECUTE pg_catalog.substr(d,1,a-1) ||
      '-- Retention is independent of capture.' || chr(10) ||
      pg_catalog.substr(d,b+1);
  ELSIF pg_catalog.strpos(d,'DELETE FROM sniper.first_launch_buys')>0 THEN
    RAISE EXCEPTION 'first_launch_prune_unexpected_body';
  END IF;
END;
$patch$;

CREATE OR REPLACE FUNCTION public.sniper_first_launch_buys_prune(p_batch_size integer DEFAULT 128)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $function$
DECLARE
  v_limit integer := greatest(1,least(coalesce(p_batch_size,128),1024));
  v_deleted integer;
  v_cutoff timestamptz := pg_catalog.clock_timestamp()-interval '3 hours';
BEGIN
  IF NOT pg_catalog.pg_try_advisory_xact_lock(83204925::bigint) THEN
    RETURN jsonb_build_object('ok',true,'busy',true,'deleted',0,'batch_size',v_limit,'retention_hours',3);
  END IF;
  WITH victims AS (
    SELECT mint FROM sniper.first_launch_buys
    WHERE received_at < v_cutoff
    ORDER BY received_at ASC LIMIT v_limit
    FOR UPDATE SKIP LOCKED
  )
  DELETE FROM sniper.first_launch_buys f USING victims v WHERE f.mint=v.mint;
  GET DIAGNOSTICS v_deleted=ROW_COUNT;
  RETURN jsonb_build_object('ok',true,'deleted',v_deleted,'batch_size',v_limit,'retention_hours',3);
END;
$function$;
REVOKE ALL ON FUNCTION public.sniper_first_launch_buys_prune(integer) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_first_launch_buys_prune(integer) TO service_role;

-- Limit Pre-Launch housekeeping too. Claims already cascade from the inbox
-- (20261224210000); retain them until the expired inbox row is deleted rather
-- than repeatedly scanning/deleting rejected claims on each invocation.
CREATE OR REPLACE FUNCTION public.sniper_pre_launch_create_events_prune(p_limit integer DEFAULT 500)
RETURNS integer LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $function$
DECLARE
  v_limit integer := greatest(1,least(coalesce(p_limit,500),500));
  v_deleted integer;
  v_now timestamptz := pg_catalog.clock_timestamp();
BEGIN
  IF NOT pg_catalog.pg_try_advisory_xact_lock(83204929::bigint) THEN RETURN 0; END IF;
  WITH stale AS (
    SELECT id FROM sniper.pre_launch_create_events
    WHERE status IN ('observed','queued','curve_ready')
      AND received_at < v_now-interval '15 seconds'
    ORDER BY received_at,id LIMIT v_limit FOR UPDATE SKIP LOCKED
  )
  UPDATE sniper.pre_launch_create_events e
    SET status='rejected',confirmation_error='stale_over_15s',updated_at=v_now
    FROM stale s WHERE e.id=s.id;
  WITH victims AS (
    SELECT id FROM sniper.pre_launch_create_events
    WHERE received_at < v_now-interval '24 hours'
    ORDER BY received_at,id LIMIT v_limit FOR UPDATE SKIP LOCKED
  )
  DELETE FROM sniper.pre_launch_create_events e USING victims v WHERE e.id=v.id;
  GET DIAGNOSTICS v_deleted=ROW_COUNT;
  RETURN v_deleted;
END;
$function$;
REVOKE ALL ON FUNCTION public.sniper_pre_launch_create_events_prune(integer) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_pre_launch_create_events_prune(integer) TO service_role;

-- Named schedules are upserts in pg_cron. Each job commits independently.
-- 61,440 First Launch rows/hour vs the old 1,536; one 1024-row batch/minute.
-- Maintain the existing 3h/48h/3d TTL semantics of the respective RPCs.
SELECT cron.schedule('sniper-first-launch-retention','* * * * *',
  'SET lock_timeout=''1s''; SET statement_timeout=''8s''; SELECT public.sniper_first_launch_buys_prune(1024);');
SELECT cron.schedule('sniper-token-trades-retention','* * * * *',
  'SET lock_timeout=''1s''; SET statement_timeout=''8s''; SELECT public.sniper_trade_prune(2000);');
SELECT cron.schedule('sniper-launches-retention','1-59/2 * * * *',
  'SET lock_timeout=''1s''; SET statement_timeout=''8s''; SELECT public.sniper_launch_prune(500);');
SELECT cron.schedule('sniper-discovery-retention','4-59/5 * * * *',
  'SET lock_timeout=''1s''; SET statement_timeout=''8s''; SELECT public.sniper_discovery_candidates_prune(500);');

SELECT cron.schedule('sniper-gmgn-retention','3-59/5 * * * *',
  'SET lock_timeout=''1s''; SET statement_timeout=''8s''; SELECT public.sniper_gmgn_events_prune(1000);');
SELECT cron.schedule('sniper-runtime-ephemeral-retention','0-59/5 * * * *',
  'SET lock_timeout=''1s''; SET statement_timeout=''8s''; SELECT public.sniper_runtime_ephemeral_prune(2000,2000);');
SELECT cron.schedule('sniper-discovery-metrics-refresh','* * * * *',
  'SET lock_timeout=''1s''; SET statement_timeout=''12s''; SELECT public.sniper_discovery_metrics_refresh_job();');

SELECT cron.schedule('sniper-pre-launch-retention','2-59/2 * * * *',
  'SET lock_timeout=''1s''; SET statement_timeout=''8s''; SELECT public.sniper_pre_launch_create_events_prune(500);');

-- Keep only 48h of completed logs from our own maintenance jobs; never
-- touch a running job or another service's history. Bounded independent batch.
SELECT cron.schedule('sniper-retention-runlog-prune','17 * * * *',$cron$
  SET lock_timeout='1s';
  SET statement_timeout='8s';
  WITH victims AS (
    SELECT d.runid FROM cron.job_run_details d
    JOIN cron.job j USING (jobid)
    WHERE j.jobname IN (
      'sniper-first-launch-retention','sniper-token-trades-retention',
      'sniper-launches-retention','sniper-discovery-retention',
      'sniper-pre-launch-retention','sniper-retention-runlog-prune',
      'sniper-gmgn-retention','sniper-runtime-ephemeral-retention',
      'sniper-discovery-metrics-refresh'
    )
      AND d.end_time < now()-interval '48 hours'
    ORDER BY d.end_time LIMIT 1000
  )
  DELETE FROM cron.job_run_details d USING victims v WHERE d.runid=v.runid;
$cron$);

-- Reuse deleted space early rather than waiting for a large dead-row fraction.
ALTER TABLE sniper.first_launch_buys SET (
  autovacuum_vacuum_scale_factor=0.05, autovacuum_vacuum_threshold=500,
  autovacuum_analyze_scale_factor=0.05, autovacuum_analyze_threshold=500
);

-- A constant-cost relation-size check (not COUNT(*) and not a disk-usage
-- measurement). Database size does NOT include WAL. Use only the aggregate WAL
-- size metadata recommended by Supabase (no file names or contents returned).
-- Return only aggregates; service-role access, never exposed to anon clients.
CREATE OR REPLACE FUNCTION public.sniper_market_storage_health()
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO ''
AS $function$
DECLARE
  db_bytes bigint := pg_catalog.pg_database_size(pg_catalog.current_database());
  market_bytes bigint := 0;
  wal_bytes bigint := NULL;
BEGIN
  SELECT coalesce(sum(pg_catalog.pg_total_relation_size(r)),0)::bigint
  INTO market_bytes
  FROM unnest(ARRAY[
    pg_catalog.to_regclass('sniper.token_trades'),
    pg_catalog.to_regclass('sniper.launches'),
    pg_catalog.to_regclass('sniper.first_launch_buys'),
    pg_catalog.to_regclass('sniper.pre_launch_create_events'),
    pg_catalog.to_regclass('sniper.dex_signal_observations'),
    pg_catalog.to_regclass('public.sniper_discovery_candidates'),
    pg_catalog.to_regclass('public.sniper_gmgn_signal_events')
  ]) AS rel(r)
  WHERE r IS NOT NULL;
  -- pg_ls_waldir is Supabase's documented WAL size metric. Managed
  -- roles may not be allowed; return null instead of dropping the health check.
  BEGIN
    SELECT coalesce(sum(size),0)::bigint INTO wal_bytes FROM pg_catalog.pg_ls_waldir();
  EXCEPTION WHEN insufficient_privilege THEN
    wal_bytes := NULL;
  END;
  RETURN jsonb_build_object(
    'database_bytes',db_bytes,'market_bytes',market_bytes,'wal_bytes',wal_bytes,
    'pressure',db_bytes >= 1073741824 OR market_bytes >= 536870912
      OR coalesce(wal_bytes >= 3221225472,false)
      OR coalesce(db_bytes+wal_bytes >= 4294967296,false),
    'read_only',pg_catalog.current_setting('default_transaction_read_only')='on'
      OR pg_catalog.pg_is_in_recovery()
  );
END;
$function$;
REVOKE ALL ON FUNCTION public.sniper_market_storage_health() FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_market_storage_health() TO service_role;
COMMIT;
