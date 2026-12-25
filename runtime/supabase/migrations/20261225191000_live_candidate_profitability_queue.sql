-- Let the runtime rank the complete attributed candidate set by observed profitability.
-- Preserve route_priority inside the MUX for per-mint lane ownership/deduplication;
-- only the final output ordering changes. Interleave lane ordinality so a large
-- Boost batch cannot consume the entire RPC LIMIT before Jupiter/Pump are returned.
DO $migration$
DECLARE
  v_definition text;
  v_order text := 'ORDER BY m.route_priority DESC,';
  v_order_pos integer;
  v_tail text;
  v_limit_pos integer;
  v_limit_text text := 'LIMIT 100;';
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_live_entry_candidates_mux_v2()'::regprocedure
  ) INTO v_definition;

  IF v_definition IS NULL THEN
    RAISE EXCEPTION 'sniper_live_entry_candidates_mux_v2() is missing';
  END IF;

  IF pg_catalog.length(v_definition) - pg_catalog.length(pg_catalog.replace(v_definition, v_order, '')) <> pg_catalog.length(v_order) THEN
    RAISE EXCEPTION 'Expected exactly one final MUX route-order fragment; refusing unsafe rewrite';
  END IF;

  v_order_pos := pg_catalog.strpos(v_definition, v_order);
  v_tail := pg_catalog.substring(v_definition FROM v_order_pos);
  v_limit_pos := pg_catalog.strpos(v_tail, v_limit_text);
  IF v_limit_pos = 0 THEN
    RAISE EXCEPTION 'Expected final MUX LIMIT 100 fragment was not found; refusing unsafe rewrite';
  END IF;

  v_definition :=
    pg_catalog.substring(v_definition FROM 1 FOR v_order_pos - 1)
    || 'ORDER BY m.ordinality,m.entry_at DESC,m.mint'
    || E'\nLIMIT 300;'
    || pg_catalog.substring(
         v_definition
         FROM v_order_pos + v_limit_pos - 1 + pg_catalog.length(v_limit_text)
       );

  EXECUTE v_definition;
END
$migration$;

COMMENT ON FUNCTION public.sniper_live_entry_candidates_mux_v2() IS
  'Live entry MUX v2: route precedence is used only for per-mint lane ownership; final candidates are interleaved by lane ordinality and ranked in the runtime by attributed profitability and current signal quality.';
