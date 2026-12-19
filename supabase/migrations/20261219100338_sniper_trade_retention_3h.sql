-- Apply via Supabase migration tooling after the database is reachable.
-- Only ephemeral market ticks are eligible. Three hours are anchored to the latest
-- available received_at; gaps in ingestion cannot erase the last valid window.
-- This does not reclaim already allocated disk blocks; compact once separately.
CREATE OR REPLACE FUNCTION public.sniper_trade_prune(p_batch_size integer DEFAULT 2000)
RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $function$
DECLARE
  v_batch_size integer := greatest(1, least(coalesce(p_batch_size, 2000), 10000));
  v_latest timestamptz;
  v_deleted integer := 0;
BEGIN
  IF pg_catalog.pg_try_advisory_xact_lock(83204921::bigint) THEN
    SELECT received_at INTO v_latest
    FROM sniper.token_trades ORDER BY received_at DESC LIMIT 1;
    IF v_latest IS NOT NULL THEN
      WITH victims AS (
        SELECT id FROM sniper.token_trades
        WHERE received_at < least(v_latest, pg_catalog.now()) - interval '3 hours'
        ORDER BY received_at ASC LIMIT v_batch_size FOR UPDATE SKIP LOCKED
      )
      DELETE FROM sniper.token_trades t USING victims v WHERE t.id = v.id;
      GET DIAGNOSTICS v_deleted = ROW_COUNT;
    END IF;
  END IF;
  RETURN pg_catalog.jsonb_build_object(
    'ok', true, 'deleted', v_deleted, 'stale_deleted', v_deleted,
    'overflow_deleted', 0, 'batch_size', v_batch_size, 'retention_hours', 3,
    'table_bytes', pg_catalog.pg_total_relation_size('sniper.token_trades'::regclass)
  );
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_trade_prune(integer) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_trade_prune(integer) TO service_role;

-- Make regular vacuum reuse space as the rolling tick window turns over.
ALTER TABLE sniper.token_trades SET (
  autovacuum_vacuum_scale_factor = 0.05,
  autovacuum_vacuum_threshold = 1000,
  autovacuum_analyze_scale_factor = 0.05,
  autovacuum_analyze_threshold = 1000
);
