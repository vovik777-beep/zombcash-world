-- Bounded retention for transient market observations only. Never touch live_orders,
-- live_order_fills, positions, wallet_transactions or financial history.
-- No bulk purge, TRUNCATE, index rebuild or VACUUM FULL during this migration.
BEGIN;
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '10s';

-- LIVE discovery/Boost uses 180-second snapshots, metrics use <=20m,
-- GMGN ingestion reads 2-5m. Historical order attribution is stored separately.
CREATE OR REPLACE FUNCTION public.sniper_discovery_candidates_prune(p_batch_size integer DEFAULT 500)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE
  v_batch_size integer := greatest(1, least(coalesce(p_batch_size, 500), 1000));
  v_deleted integer := 0;
BEGIN
  IF NOT pg_catalog.pg_try_advisory_xact_lock(83204924::bigint) THEN
    RETURN pg_catalog.jsonb_build_object(
      'ok', true, 'busy', true, 'deleted', 0,
      'batch_size', v_batch_size, 'retention_days', 1
    );
  END IF;

  WITH victims AS (
    SELECT mint
    FROM public.sniper_discovery_candidates
    WHERE last_seen_at < pg_catalog.now() - interval '24 hours'
    ORDER BY last_seen_at ASC, mint
    LIMIT v_batch_size
    FOR UPDATE SKIP LOCKED
  )
  DELETE FROM public.sniper_discovery_candidates c
  USING victims v
  WHERE c.mint = v.mint;

  GET DIAGNOSTICS v_deleted = ROW_COUNT;

  RETURN pg_catalog.jsonb_build_object(
    'ok', true, 'deleted', v_deleted,
    'batch_size', v_batch_size, 'retention_days', 1
  );
END;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_gmgn_events_prune(p_batch_size integer DEFAULT 2000)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE
  v_batch_size integer := greatest(1, least(coalesce(p_batch_size, 2000), 5000));
  v_deleted integer := 0;
BEGIN
  IF pg_catalog.pg_try_advisory_xact_lock(83204923::bigint) THEN
    WITH victims AS (
      SELECT id
      FROM public.sniper_gmgn_signal_events
      WHERE received_at < pg_catalog.now() - interval '24 hours'
      ORDER BY received_at ASC, id ASC
      LIMIT v_batch_size
      FOR UPDATE SKIP LOCKED
    )
    DELETE FROM public.sniper_gmgn_signal_events e
    USING victims v
    WHERE e.id = v.id;

    GET DIAGNOSTICS v_deleted = ROW_COUNT;
  END IF;

  RETURN pg_catalog.jsonb_build_object(
    'ok', true,
    'deleted', v_deleted,
    'batch_size', v_batch_size,
    'retention_days', 1,
    'table_bytes', pg_catalog.pg_total_relation_size('public.sniper_gmgn_signal_events'::regclass)
  );
END;
$function$;

-- Confirm/ready/prepare use the original 15s window. Old transient claims
-- cascade through pre_launch_create_claims_create_id_fkey ON DELETE CASCADE.
CREATE OR REPLACE FUNCTION public.sniper_pre_launch_create_events_prune(p_limit integer DEFAULT 500)
 RETURNS integer
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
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
    WHERE received_at < v_now-interval '6 hours'
    ORDER BY received_at,id LIMIT v_limit FOR UPDATE SKIP LOCKED
  )
  DELETE FROM sniper.pre_launch_create_events e USING victims v WHERE e.id=v.id;
  GET DIAGNOSTICS v_deleted=ROW_COUNT;
  RETURN v_deleted;
END;
$function$;

-- Keep price mark / first-launch cleanup unchanged; one dedicated CREATE job.
CREATE OR REPLACE FUNCTION public.sniper_runtime_ephemeral_prune(p_event_batch integer DEFAULT 2000, p_mark_batch integer DEFAULT 2000)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE
  v_event_batch integer := greatest(1, least(coalesce(p_event_batch,2000),2000));
  v_mark_batch integer := greatest(1, least(coalesce(p_mark_batch,2000),2000));
  v_event_deleted integer := 0;
  v_claim_deleted integer := 0;
  v_mark_deleted integer := 0;
  v_first_launch_deleted integer := 0;
BEGIN
  IF NOT pg_catalog.pg_try_advisory_xact_lock(83204925::bigint) THEN
    RETURN pg_catalog.jsonb_build_object('ok',true,'busy',true,'events_deleted',0,'claims_deleted',0,'marks_deleted',0,'first_launch_deleted',0);
  END IF;

  -- CREATE and its transient claims are owned exclusively by the dedicated 6h job.
  -- Return the legacy counters as zero for compatibility with existing monitoring.
  WITH victims AS (
    SELECT m.ctid FROM sniper.live_position_price_marks m
     WHERE m.observed_at < pg_catalog.now()-interval '2 minutes'
       AND NOT EXISTS (
         SELECT 1 FROM sniper.positions p
          WHERE p.mint=m.mint AND p.status IN ('open','pending','parked','sell_pending')
       )
     ORDER BY m.observed_at ASC LIMIT v_mark_batch FOR UPDATE SKIP LOCKED
  )
  DELETE FROM sniper.live_position_price_marks m USING victims v WHERE m.ctid=v.ctid;
  GET DIAGNOSTICS v_mark_deleted = ROW_COUNT;

  WITH victims AS (
    SELECT f.signature FROM sniper.first_launch_buys f
     WHERE f.event_at < pg_catalog.now()-interval '3 hours'
     ORDER BY f.event_at ASC,f.signature ASC
     LIMIT v_event_batch FOR UPDATE SKIP LOCKED
  )
  DELETE FROM sniper.first_launch_buys f USING victims v WHERE f.signature=v.signature;
  GET DIAGNOSTICS v_first_launch_deleted = ROW_COUNT;

  RETURN pg_catalog.jsonb_build_object(
    'ok',true,'events_deleted',v_event_deleted,'claims_deleted',v_claim_deleted,
    'marks_deleted',v_mark_deleted,'first_launch_deleted',v_first_launch_deleted,
    'event_retention_days',0.25,'event_retention_hours',6,'mark_retention_minutes',2,'first_launch_retention_hours',3,
    'event_batch',v_event_batch,'mark_batch',v_mark_batch
  );
END;
$function$;


DO $retention_cron$
DECLARE
  v_id bigint;
  v_command text;
BEGIN
  SELECT jobid INTO v_id FROM cron.job WHERE jobname='sniper-discovery-retention';
  IF v_id IS NOT NULL THEN
    PERFORM cron.alter_job(v_id,
      active=>true, command => 'SET lock_timeout=''1s''; SET statement_timeout=''8s''; SELECT public.sniper_discovery_candidates_prune(1000);');
  ELSE
    PERFORM cron.schedule('sniper-discovery-retention','4-59/5 * * * *',
      'SET lock_timeout=''1s''; SET statement_timeout=''8s''; SELECT public.sniper_discovery_candidates_prune(1000);');
  END IF;
  -- Preserve the existing GMGN budget (1000/5min). If the job is absent, restore it.
  IF NOT EXISTS (SELECT 1 FROM cron.job WHERE jobname='sniper-gmgn-retention' AND active) THEN
    PERFORM cron.schedule('sniper-gmgn-retention','3-59/5 * * * *',
      'SET lock_timeout=''1s''; SET statement_timeout=''8s''; SELECT public.sniper_gmgn_events_prune(1000);');
  END IF;

  -- Deactivate (rather than delete) the duplicate so its run history remains visible.
  FOR v_id IN SELECT jobid FROM cron.job WHERE jobname='pre-launch-create-events-retention' AND active
  LOOP
    PERFORM cron.alter_job(v_id,active=>false);
  END LOOP;

  SELECT jobid INTO v_id FROM cron.job WHERE jobname='sniper-pre-launch-retention';
  IF v_id IS NULL THEN
    PERFORM cron.schedule('sniper-pre-launch-retention','* * * * *',
      'SET lock_timeout=''1s''; SET statement_timeout=''8s''; SELECT public.sniper_pre_launch_create_events_prune(500);');
  ELSE
    PERFORM cron.alter_job(v_id,schedule=>'* * * * *',active=>true,
      command=>'SET lock_timeout=''1s''; SET statement_timeout=''8s''; SELECT public.sniper_pre_launch_create_events_prune(500);');
  END IF;

  -- Let the existing bounded cron-runlog job age out the disabled duplicate's history.
  SELECT jobid, command INTO v_id,v_command FROM cron.job WHERE jobname='sniper-retention-runlog-prune';
  IF v_id IS NOT NULL AND pg_catalog.strpos(v_command,'''pre-launch-create-events-retention''')=0
      AND pg_catalog.strpos(v_command,'''sniper-pre-launch-retention''')>0 THEN
    PERFORM cron.alter_job(v_id,command=>pg_catalog.replace(v_command,
      '''sniper-pre-launch-retention''','''sniper-pre-launch-retention'',''pre-launch-create-events-retention'''));
  END IF;

  IF (SELECT count(*) FROM cron.job WHERE active AND command LIKE '%sniper_pre_launch_create_events_prune(%')<>1
     OR NOT EXISTS (SELECT 1 FROM cron.job WHERE jobname='sniper-pre-launch-retention' AND active AND schedule='* * * * *') THEN
    RAISE EXCEPTION 'pre_launch_retention_job_not_unique';
  END IF;
END;
$retention_cron$;

-- Verify dependency before allowing future scheduled deletes. No financial FK may
-- point to a retention table. The one allowed edge is transient claims -> CREATE.
DO $retention_dependency$
BEGIN
  IF EXISTS (
    SELECT 1 FROM pg_catalog.pg_constraint
    WHERE contype='f' AND confrelid IN (
      'public.sniper_discovery_candidates'::regclass,
      'public.sniper_gmgn_signal_events'::regclass,
      'sniper.pre_launch_create_events'::regclass)
      AND NOT (conrelid='sniper.pre_launch_create_claims'::regclass
        AND confrelid='sniper.pre_launch_create_events'::regclass AND confdeltype='c')
  ) THEN RAISE EXCEPTION 'unexpected_retention_foreign_key'; END IF;
  IF NOT EXISTS (
    SELECT 1 FROM pg_catalog.pg_constraint
    WHERE contype='f' AND conrelid='sniper.pre_launch_create_claims'::regclass
      AND confrelid='sniper.pre_launch_create_events'::regclass AND confdeltype='c'
  ) THEN RAISE EXCEPTION 'pre_launch_claim_cascade_missing'; END IF;
END;
$retention_dependency$;
NOTIFY pgrst, 'reload schema';
COMMIT;
