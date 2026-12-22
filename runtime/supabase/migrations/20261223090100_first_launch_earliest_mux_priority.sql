-- Preserve earliest First Launch ordering through the Live candidate MUX.
-- Other Pump modes and DEX/Boost lane ordering remain unchanged.
BEGIN;
SET LOCAL lock_timeout='3s';

DO $migration$
DECLARE
  current_definition text;
  updated_definition text;
  old_order text := 'row_number() OVER (ORDER BY p.entry_at DESC, p.mint) AS ordinality';
  new_order text := 'row_number() OVER (ORDER BY CASE WHEN sniper.first_buy_only_active() THEN p.entry_at END ASC, p.entry_at DESC, p.mint) AS ordinality';
BEGIN
  SELECT pg_get_functiondef(
    'public.sniper_live_entry_candidates_mux_v2()'::regprocedure
  ) INTO current_definition;

  updated_definition := replace(current_definition, old_order, new_order);
  IF updated_definition = current_definition THEN
    RAISE EXCEPTION 'expected Pump ordering fragment not found in Live MUX v2';
  END IF;

  EXECUTE updated_definition;
END;
$migration$;

COMMIT;
