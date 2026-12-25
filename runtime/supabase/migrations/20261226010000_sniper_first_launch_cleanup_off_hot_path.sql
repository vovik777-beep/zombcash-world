-- Move First Launch retention out of the per-event BUY capture transaction.
-- Keep the existing 3-hour retention; this changes only when cleanup runs.
BEGIN;
SET LOCAL lock_timeout='2s';
SET LOCAL statement_timeout='15s';

-- The existing received_at index supports this bounded expiry scan.
-- This partial index narrows the retry worker to fresh, still-unenriched rows.
CREATE INDEX IF NOT EXISTS first_launch_buys_enrichment_due_idx
  ON sniper.first_launch_buys (received_at DESC)
  WHERE aggregator_at IS NULL AND enrichment_attempts < 4;

CREATE OR REPLACE FUNCTION public.sniper_first_launch_buys_prune(p_batch_size integer DEFAULT 128)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_batch_size integer := greatest(1, least(coalesce(p_batch_size, 128), 512));
  v_deleted integer := 0;
BEGIN
  IF NOT pg_catalog.pg_try_advisory_xact_lock(83204925::bigint) THEN
    RETURN pg_catalog.jsonb_build_object('ok', true, 'busy', true, 'deleted', 0,
      'batch_size', v_batch_size, 'retention_hours', 3);
  END IF;

  WITH victims AS (
    SELECT mint
    FROM sniper.first_launch_buys
    WHERE received_at < pg_catalog.clock_timestamp() - interval '3 hours'
    ORDER BY received_at ASC
    LIMIT v_batch_size
    FOR UPDATE SKIP LOCKED
  )
  DELETE FROM sniper.first_launch_buys f
  USING victims v
  WHERE f.mint = v.mint;

  GET DIAGNOSTICS v_deleted = ROW_COUNT;
  RETURN pg_catalog.jsonb_build_object('ok', true, 'deleted', v_deleted,
    'batch_size', v_batch_size, 'retention_hours', 3);
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_first_launch_buys_prune(integer) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_first_launch_buys_prune(integer) TO service_role;

-- Patch only the bounded DELETE block in the existing capture RPC. Refuse to
-- proceed if its exact 3-hour expiry logic is not present.
DO $patch$
DECLARE
  v_definition text;
  v_start integer;
  v_end integer;
  v_block text;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_first_launch_buy_capture_batch(jsonb)'::regprocedure
  ) INTO v_definition;

  v_start := pg_catalog.strpos(v_definition, 'DELETE FROM sniper.first_launch_buys f USING (');
  IF v_start = 0 THEN
    RAISE EXCEPTION 'first_launch_capture_prune_block_not_found';
  END IF;

  v_end := pg_catalog.strpos(pg_catalog.substr(v_definition, v_start), 'expired.mint=f.mint;');
  IF v_end = 0 THEN
    RAISE EXCEPTION 'first_launch_capture_prune_block_end_not_found';
  END IF;
  v_end := v_start + v_end + pg_catalog.length('expired.mint=f.mint;') - 1;
  v_block := pg_catalog.substr(v_definition, v_start, v_end - v_start + 1);

  IF pg_catalog.strpos(v_block, 'received_at<clock_timestamp()-interval ''3 hours''') = 0
     OR pg_catalog.strpos(v_block, 'ORDER BY received_at LIMIT 128') = 0 THEN
    RAISE EXCEPTION 'first_launch_capture_prune_block_changed';
  END IF;

  v_definition := pg_catalog.substr(v_definition, 1, v_start - 1)
    || '-- Expiry runs independently via sniper_first_launch_buys_prune.'
    || pg_catalog.substr(v_definition, v_end + 1);

  EXECUTE v_definition;
END;
$patch$;

-- Run cleanup independently and in a small bounded batch every five minutes.
SELECT cron.unschedule(jobid)
FROM cron.job
WHERE jobname = 'sniper-first-launch-retention';

SELECT cron.schedule(
  'sniper-first-launch-retention',
  '*/5 * * * *',
  'select public.sniper_first_launch_buys_prune(128);'
);
COMMIT;
