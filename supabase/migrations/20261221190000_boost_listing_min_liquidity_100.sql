-- Boost / Listing (including Telegram-routed discovery signals) must have
-- at least $100 of reported pool liquidity before it can enter the live lane.
-- NULL is treated as zero: missing liquidity data must not authorize a BUY.
--
-- The candidate RPC is also rechecked by sniper_live_boost_listing_order_prepare,
-- so this is enforced both at candidate selection and at final order preparation.
DO $migration$
DECLARE
  definition text;
  needle text := 'WHERE c.last_seen_at BETWEEN';
  replacement text := E'WHERE c.liquidity_usd >= 100\n    AND c.last_seen_at BETWEEN';
  start_at integer;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_live_boost_listing_entry_candidates()'::regprocedure
  ) INTO definition;

  start_at := pg_catalog.strpos(definition, needle);
  IF start_at = 0
     OR pg_catalog.strpos(pg_catalog.substr(definition, start_at + pg_catalog.length(needle)), needle) > 0 THEN
    RAISE EXCEPTION 'unexpected_boost_listing_candidate_function_definition';
  END IF;

  IF pg_catalog.strpos(definition, 'c.liquidity_usd >= 100') > 0 THEN
    RETURN;
  END IF;

  definition := pg_catalog.overlay(
    definition PLACING replacement FROM start_at FOR pg_catalog.length(needle)
  );
  EXECUTE definition;
END;
$migration$;

NOTIFY pgrst, 'reload schema';
