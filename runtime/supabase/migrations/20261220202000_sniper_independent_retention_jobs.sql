-- Keep market-data retention independent of the bot process.
-- Permanent positions, orders, signatures, fills and wallet ledgers are not touched.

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
    RETURN pg_catalog.jsonb_build_object('ok', true, 'busy', true, 'deleted', 0,
      'batch_size', v_batch_size, 'retention_days', 7);
  END IF;

  WITH victims AS (
    SELECT mint
    FROM public.sniper_discovery_candidates
    WHERE last_seen_at < pg_catalog.now() - interval '7 days'
    ORDER BY last_seen_at ASC, mint
    LIMIT v_batch_size
    FOR UPDATE SKIP LOCKED
  )
  DELETE FROM public.sniper_discovery_candidates c
  USING victims v
  WHERE c.mint = v.mint;

  GET DIAGNOSTICS v_deleted = ROW_COUNT;
  RETURN pg_catalog.jsonb_build_object('ok', true, 'deleted', v_deleted,
    'batch_size', v_batch_size, 'retention_days', 7);
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_discovery_candidates_prune(integer) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_discovery_candidates_prune(integer) TO service_role;

DO $schedule$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM cron.job WHERE jobname = 'sniper-token-trades-retention') THEN
    PERFORM cron.schedule('sniper-token-trades-retention', '1-59/5 * * * *',
      'select public.sniper_trade_prune(2000);');
  END IF;
  IF NOT EXISTS (SELECT 1 FROM cron.job WHERE jobname = 'sniper-launches-retention') THEN
    PERFORM cron.schedule('sniper-launches-retention', '1-59/5 * * * *',
      'select public.sniper_launch_prune(500);');
  END IF;
  IF NOT EXISTS (SELECT 1 FROM cron.job WHERE jobname = 'sniper-discovery-retention') THEN
    PERFORM cron.schedule('sniper-discovery-retention', '5,20,35,50 * * * *',
      'select public.sniper_discovery_candidates_prune(500);');
  END IF;
END;
$schedule$;
