-- Fail closed for Live entries unless Smart Money has been removed from the primary candidate mux.
-- The Smart Money strategy runs only through its separate database/workers.

CREATE OR REPLACE FUNCTION public.sniper_live_engine_health()
RETURNS jsonb
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_result jsonb;
  v_checks jsonb;
  v_entry_ok boolean;
  v_smart_money_isolated boolean;
  v_paper_source text;
  v_entry_source text;
  v_mux_source text;
BEGIN
  v_result := public.sniper_live_engine_health_legacy();
  v_checks := v_result -> 'checks';

  SELECT p.prosrc INTO v_paper_source
  FROM pg_catalog.pg_proc p
  WHERE p.oid = pg_catalog.to_regprocedure('public.sniper_paper_engine_process(text)');

  SELECT p.prosrc INTO v_entry_source
  FROM pg_catalog.pg_proc p
  WHERE p.oid = pg_catalog.to_regprocedure('public.sniper_live_entry_candidates()');

  SELECT p.prosrc INTO v_mux_source
  FROM pg_catalog.pg_proc p
  WHERE p.oid = pg_catalog.to_regprocedure('public.sniper_live_entry_candidates_mux()');

  v_smart_money_isolated :=
    pg_catalog.strpos(coalesce(v_mux_source, ''), 'sniper_live_smart_money_entry_candidates') = 0;

  v_entry_ok :=
    pg_catalog.strpos(coalesce(v_paper_source, ''), 'min_buy_count') > 0
    AND pg_catalog.strpos(coalesce(v_entry_source, ''), 'count(DISTINCT t.trader)') > 0
    AND pg_catalog.strpos(coalesce(v_entry_source, ''), 's.min_buy_count') > 0
    AND pg_catalog.strpos(coalesce(v_entry_source, ''), 's.buy_window_seconds') > 0
    AND pg_catalog.strpos(coalesce(v_entry_source, ''), 't.trader IS DISTINCT FROM e.creator') > 0
    AND pg_catalog.strpos(coalesce(v_entry_source, ''), 't.received_at-t.event_at<=interval ''25 seconds''') > 0
    AND pg_catalog.strpos(coalesce(v_entry_source, ''), 'interval ''25 seconds''') > 0
    AND pg_catalog.strpos(coalesce(v_entry_source, ''), 'greatest(0.01::numeric,2*sig.sell_sol)') > 0
    AND pg_catalog.strpos(coalesce(v_entry_source, ''), 'greatest(0.03::numeric,1.5*m.sell_sol)') > 0
    AND pg_catalog.strpos(coalesce(v_entry_source, ''), 'sig.top_buyer_sol<=0.60*sig.buy_sol') > 0
    AND pg_catalog.strpos(coalesce(v_entry_source, ''), 'm.top_buyer_sol<=0.70*m.buy_sol') > 0;

  v_checks := pg_catalog.jsonb_set(
    v_checks, '{entry_buy_count_filter}', pg_catalog.to_jsonb(v_entry_ok), true
  );
  v_checks := pg_catalog.jsonb_set(
    v_checks, '{smart_money_isolated}', pg_catalog.to_jsonb(v_smart_money_isolated), true
  );

  v_result := pg_catalog.jsonb_set(v_result, '{checks}', v_checks, true);
  v_result := pg_catalog.jsonb_set(
    v_result,
    '{ready}',
    pg_catalog.to_jsonb(
      NOT EXISTS (
        SELECT 1
        FROM pg_catalog.jsonb_each(v_checks) AS item(key, value)
        WHERE item.value IS DISTINCT FROM 'true'::jsonb
      )
    ),
    true
  );

  RETURN v_result;
END;
$function$;
