-- Make high-frequency retention invocations cheap when no rows are expired.
-- Preserve token_trades 3h retention and Pre-Launch event 24h audit retention.
BEGIN;
SET LOCAL lock_timeout='3s';

CREATE OR REPLACE FUNCTION public.sniper_trade_prune(p_batch_size integer DEFAULT 2000)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_batch_size integer := greatest(1, least(coalesce(p_batch_size, 2000), 10000));
  v_deleted integer := 0;
  v_cutoff timestamptz := pg_catalog.clock_timestamp() - interval '3 hours';
BEGIN
  IF NOT pg_catalog.pg_try_advisory_xact_lock(83204921::bigint) THEN
    RETURN pg_catalog.jsonb_build_object(
      'ok', true, 'busy', true, 'deleted', 0,
      'batch_size', v_batch_size, 'retention_hours', 3
    );
  END IF;

  IF NOT EXISTS (
    SELECT 1 FROM sniper.token_trades
    WHERE received_at < v_cutoff
    LIMIT 1
  ) THEN
    RETURN pg_catalog.jsonb_build_object(
      'ok', true, 'deleted', 0, 'batch_size', v_batch_size,
      'retention_hours', 3, 'cutoff', v_cutoff
    );
  END IF;

  WITH victims AS (
    SELECT id
    FROM sniper.token_trades
    WHERE received_at < v_cutoff
    ORDER BY received_at ASC
    LIMIT v_batch_size
    FOR UPDATE SKIP LOCKED
  )
  DELETE FROM sniper.token_trades t
  USING victims v
  WHERE t.id = v.id;

  GET DIAGNOSTICS v_deleted = ROW_COUNT;

  RETURN pg_catalog.jsonb_build_object(
    'ok', true, 'deleted', v_deleted,
    'batch_size', v_batch_size, 'retention_hours', 3,
    'cutoff', v_cutoff,
    'table_bytes', pg_catalog.pg_total_relation_size('sniper.token_trades'::regclass)
  );
END;
$function$;

CREATE INDEX IF NOT EXISTS pre_launch_create_pending_live_idx
  ON sniper.pre_launch_create_events (received_at, id)
  WHERE status IN ('observed','queued','curve_ready');

CREATE OR REPLACE FUNCTION public.sniper_pre_launch_create_events_prune(p_limit integer DEFAULT 500)
RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_deleted integer := 0;
  v_staled integer := 0;
BEGIN
  WITH stale AS (
    SELECT id
    FROM sniper.pre_launch_create_events
    WHERE status IN ('observed','queued','curve_ready')
      AND received_at < clock_timestamp()-interval '15 seconds'
    ORDER BY received_at,id
    LIMIT greatest(1,least(coalesce(p_limit,500),500))
    FOR UPDATE SKIP LOCKED
  ), updated AS (
    UPDATE sniper.pre_launch_create_events e
    SET status='rejected',
        confirmation_error='stale_over_15s',
        updated_at=clock_timestamp()
    FROM stale s
    WHERE e.id=s.id
    RETURNING e.id
  )
  SELECT count(*)::integer INTO v_staled FROM updated;

  DELETE FROM sniper.pre_launch_create_claims c
  USING sniper.pre_launch_create_events e
  WHERE e.id=c.create_id
    AND e.status='rejected'
    AND e.received_at < clock_timestamp()-interval '15 seconds';

  WITH victims AS (
    SELECT id
    FROM sniper.pre_launch_create_events
    WHERE received_at < clock_timestamp()-interval '24 hours'
    ORDER BY received_at,id
    LIMIT greatest(1,least(coalesce(p_limit,500),500))
    FOR UPDATE SKIP LOCKED
  )
  DELETE FROM sniper.pre_launch_create_events e
  USING victims v
  WHERE e.id=v.id;

  GET DIAGNOSTICS v_deleted=ROW_COUNT;
  RETURN v_deleted;
END;
$function$;

COMMIT;
