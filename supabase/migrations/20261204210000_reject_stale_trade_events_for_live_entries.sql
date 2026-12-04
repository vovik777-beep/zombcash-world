DO $$
DECLARE
  v_def text;
  v_old text := E'AND stats.last_event_at IS NOT NULL\n    AND stats.last_received_at >= pg_catalog.now() - interval ''20 seconds''';
  v_new text := E'AND stats.last_event_at IS NOT NULL\n    -- Reject delayed backfilled trades: the actual chain event must be recent.\n    AND stats.last_event_at >= pg_catalog.now() - interval ''8 seconds''\n    AND stats.last_received_at >= pg_catalog.now() - interval ''8 seconds''';
BEGIN
  v_def := pg_catalog.pg_get_functiondef('public.sniper_live_entry_candidates()'::regprocedure);
  IF position(v_old in v_def) = 0 THEN
    RAISE EXCEPTION 'expected entry freshness clause not found; no change applied';
  END IF;
  v_def := replace(v_def, v_old, v_new);
  EXECUTE v_def;
END $$;
