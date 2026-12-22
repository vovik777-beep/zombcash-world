-- Give the active First Launch lane global priority in the runtime MUX v2.
-- The Pump lane delegates to first_launch_buy_candidates() while first_buy_only_active()
-- is true, so its existing ordinality is already earliest-first.
DO $migration$
DECLARE
  v_definition text;
  v_old text := 'p.ordinality, 1 AS route_priority';
  v_new text := 'p.ordinality, CASE WHEN sniper.first_buy_only_active() THEN 4 ELSE 1 END AS route_priority';
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_live_entry_candidates_mux_v2()'::regprocedure
  ) INTO v_definition;

  IF v_definition IS NULL THEN
    RAISE EXCEPTION 'sniper_live_entry_candidates_mux_v2() is missing';
  END IF;

  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'Expected Pump route priority fragment was not found; refusing unsafe rewrite';
  END IF;

  IF pg_catalog.length(v_definition) - pg_catalog.length(pg_catalog.replace(v_definition, v_old, '')) <> pg_catalog.length(v_old) THEN
    RAISE EXCEPTION 'Expected exactly one Pump route priority fragment; refusing ambiguous rewrite';
  END IF;

  v_definition := pg_catalog.replace(v_definition, v_old, v_new);
  EXECUTE v_definition;
END
$migration$;

COMMENT ON FUNCTION public.sniper_live_entry_candidates_mux_v2() IS
  'Live entry MUX v2: First Launch Pump candidates globally precede Boost/Listing and DEX/Jupiter while First Launch mode is active; all existing lane gates and deduplication remain intact.';
