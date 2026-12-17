-- Update the readiness probe to recognize the momentum/pullback entry contract.
-- Preserve the existing readiness checks and only replace the obsolete
-- first-buy-specific source assertions.
DO $$
BEGIN
  IF pg_catalog.to_regprocedure('public.sniper_live_engine_health_legacy()') IS NULL THEN
    ALTER FUNCTION public.sniper_live_engine_health() RENAME TO sniper_live_engine_health_legacy;
  END IF;
END;
$$;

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
  v_paper_source text;
  v_entry_source text;
BEGIN
  v_result := public.sniper_live_engine_health_legacy();
  v_checks := v_result -> 'checks';

  SELECT p.prosrc INTO v_paper_source
  FROM pg_catalog.pg_proc p
  WHERE p.oid = pg_catalog.to_regprocedure('public.sniper_paper_engine_process(text)');

  SELECT p.prosrc INTO v_entry_source
  FROM pg_catalog.pg_proc p
  WHERE p.oid = pg_catalog.to_regprocedure('public.sniper_live_entry_candidates()');

  v_entry_ok :=
    pg_catalog.strpos(coalesce(v_paper_source, ''), 'min_buy_count') > 0
    AND pg_catalog.strpos(coalesce(v_entry_source, ''), 'independent_buyers') > 0
    AND pg_catalog.strpos(coalesce(v_entry_source, ''), 'pullback_peak') > 0
    AND pg_catalog.strpos(coalesce(v_entry_source, ''), 'latest_curve_sol') > 0;

  v_checks := pg_catalog.jsonb_set(
    v_checks, '{entry_buy_count_filter}', pg_catalog.to_jsonb(v_entry_ok), true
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

REVOKE ALL ON FUNCTION public.sniper_live_engine_health() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_engine_health() TO service_role;
