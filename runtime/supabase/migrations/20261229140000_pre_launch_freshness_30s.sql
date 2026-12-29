-- Widen only the Pre-Launch CREATE freshness window from 15s to 30s.
-- Preserve the separate 30s claim/idempotency lease and all market-quality gates.
BEGIN;
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '10s';

DO $pre_launch_freshness_30s$
DECLARE
  v record;
  v_definition text;
  v_updated text;
  v_window_token constant text := 'interval ''15 seconds''';
  v_reason_token constant text := 'stale_over_15s';
  v_window_count integer;
  v_reason_count integer;
BEGIN
  FOR v IN
    SELECT *
    FROM (VALUES
      ('public.sniper_pre_launch_create_upsert(text,text,bigint,text,text,text,bigint,jsonb)'::regprocedure, 1, 1),
      ('public.sniper_pre_launch_create_confirm(text,text,bigint,text,bigint,text)'::regprocedure, 4, 1),
      ('public.sniper_pre_launch_create_pending(integer)'::regprocedure, 1, 0),
      ('public.sniper_pre_launch_ready_targets(integer)'::regprocedure, 1, 0),
      ('public.sniper_live_pre_launch_order_prepare(bigint,uuid,text,numeric)'::regprocedure, 1, 0),
      ('public.sniper_pre_launch_create_events_prune(integer)'::regprocedure, 1, 1),
      ('public.sniper_pre_launch_entry_price_gate(text,timestamptz)'::regprocedure, 1, 0)
    ) AS functions(function_oid, expected_window_count, expected_reason_count)
  LOOP
    v_definition := pg_catalog.pg_get_functiondef(v.function_oid);

    v_window_count :=
      (pg_catalog.length(v_definition) -
       pg_catalog.length(pg_catalog.replace(v_definition, v_window_token, '')))
      / pg_catalog.length(v_window_token);
    v_reason_count :=
      (pg_catalog.length(v_definition) -
       pg_catalog.length(pg_catalog.replace(v_definition, v_reason_token, '')))
      / pg_catalog.length(v_reason_token);

    IF v_window_count <> v.expected_window_count THEN
      RAISE EXCEPTION 'pre_launch_freshness_window_anchor_mismatch_%_expected_%_got_%',
        v.function_oid, v.expected_window_count, v_window_count;
    END IF;
    IF v_reason_count <> v.expected_reason_count THEN
      RAISE EXCEPTION 'pre_launch_freshness_reason_anchor_mismatch_%_expected_%_got_%',
        v.function_oid, v.expected_reason_count, v.reason_count;
    END IF;

    v_updated := pg_catalog.replace(v_definition, v_window_token, 'interval ''30 seconds''');
    v_updated := pg_catalog.replace(v_updated, v_reason_token, 'stale_over_30s');

    IF pg_catalog.strpos(v_updated, v_window_token) > 0
       OR pg_catalog.strpos(v_updated, v_reason_token) > 0 THEN
      RAISE EXCEPTION 'pre_launch_freshness_15s_remains_%', v.function_oid;
    END IF;

    EXECUTE v_updated;
  END LOOP;
END;
$pre_launch_freshness_30s$;

NOTIFY pgrst, 'reload schema';
COMMIT;
