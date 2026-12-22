-- Align Live engine readiness validation with the First Launch entry policy.
-- First Launch intentionally bypasses market buy-count and social filters;
-- the legacy/Dex entry lane must continue to retain those checks.
BEGIN;
SET LOCAL lock_timeout='3s';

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
  v_social_ok boolean;
  v_smart_money_isolated boolean;
  v_paper_source text;
  v_entry_source text;
  v_first_buy_source text;
  v_legacy_source text;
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

  SELECT p.prosrc INTO v_first_buy_source
  FROM pg_catalog.pg_proc p
  WHERE p.oid = pg_catalog.to_regprocedure('sniper.first_launch_buy_candidates()');

  SELECT p.prosrc INTO v_legacy_source
  FROM pg_catalog.pg_proc p
  WHERE p.oid = pg_catalog.to_regprocedure('sniper.legacy_live_entry_candidates_before_first_buy()');

  SELECT p.prosrc INTO v_mux_source
  FROM pg_catalog.pg_proc p
  WHERE p.oid = pg_catalog.to_regprocedure('public.sniper_live_entry_candidates_mux()');

  v_smart_money_isolated :=
    pg_catalog.strpos(coalesce(v_mux_source, ''), 'sniper_live_smart_money_entry_candidates') = 0;

  -- First Launch has no buy-count/market-activity gates. Keep those
  -- protections on the legacy entry lane and paper engine.
  v_entry_ok :=
    pg_catalog.strpos(coalesce(v_paper_source, ''), 'min_buy_count') > 0
    AND pg_catalog.to_regprocedure('sniper.first_buy_only_active()') IS NOT NULL
    AND pg_catalog.strpos(coalesce(v_entry_source, ''), 'sniper.first_buy_only_active()') > 0
    AND pg_catalog.strpos(coalesce(v_entry_source, ''), 'sniper.first_launch_buy_candidates()') > 0
    AND pg_catalog.strpos(coalesce(v_entry_source, ''), 'sniper.legacy_live_entry_candidates_before_first_buy()') > 0
    AND pg_catalog.strpos(coalesce(v_first_buy_source, ''), 'f.buys_m5') = 0
    AND pg_catalog.strpos(coalesce(v_first_buy_source, ''), 'f.sells_m5') = 0
    AND pg_catalog.strpos(coalesce(v_first_buy_source, ''), 's.min_buy_count') = 0
    AND pg_catalog.strpos(coalesce(v_legacy_source, ''), 'count(DISTINCT t.trader)') > 0
    AND pg_catalog.strpos(coalesce(v_legacy_source, ''), 's.min_buy_count') > 0
    AND pg_catalog.strpos(coalesce(v_legacy_source, ''), 's.buy_window_seconds') > 0
    AND pg_catalog.strpos(coalesce(v_legacy_source, ''), 't.trader IS DISTINCT FROM e.creator') > 0;

  -- Social requirements remain enforced for Paper and legacy entries, but
  -- must not block First Launch's earliest independent BUY.
  v_social_ok :=
    pg_catalog.strpos(coalesce(v_paper_source, ''), 'require_socials') > 0
    AND pg_catalog.strpos(coalesce(v_first_buy_source, ''), 'require_socials') = 0
    AND pg_catalog.strpos(coalesce(v_first_buy_source, ''), 'token_social_status') = 0
    AND pg_catalog.strpos(coalesce(v_legacy_source, ''), 'NOT s.require_socials OR EXISTS') > 0
    AND pg_catalog.strpos(coalesce(v_legacy_source, ''), 'sniper.token_social_status') > 0
    AND pg_catalog.strpos(coalesce(v_legacy_source, ''), 'ss.has_socials IS TRUE') > 0;

  v_checks := pg_catalog.jsonb_set(v_checks, '{entry_buy_count_filter}', pg_catalog.to_jsonb(v_entry_ok), true);
  v_checks := pg_catalog.jsonb_set(v_checks, '{entry_social_filter}', pg_catalog.to_jsonb(v_social_ok), true);
  v_checks := pg_catalog.jsonb_set(v_checks, '{smart_money_isolated}', pg_catalog.to_jsonb(v_smart_money_isolated), true);

  v_result := pg_catalog.jsonb_set(v_result, '{checks}', v_checks, true);
  v_result := pg_catalog.jsonb_set(
    v_result,
    '{ready}',
    pg_catalog.to_jsonb(
      NOT EXISTS (
        SELECT 1 FROM pg_catalog.jsonb_each(v_checks) AS item(key, value)
        WHERE item.value IS DISTINCT FROM 'true'::jsonb
      )
    ),
    true
  );
  RETURN v_result;
END;
$function$;

COMMIT;
