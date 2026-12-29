-- Raise the DEX entry upper price-change guard from +20% to +200%.
-- Keep the existing +0.2% lower bound and every other DEX safety gate unchanged.
BEGIN;
SET LOCAL lock_timeout = '3s';

DO $dex_entry_price_range$
DECLARE
  v_definition text;
  v_old text := 'f.last_price BETWEEN f.initial_buy_price*1.002 AND f.initial_buy_price*1.20';
  v_new text := 'f.last_price BETWEEN f.initial_buy_price*1.002 AND f.initial_buy_price*3.00';
  v_count integer;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'sniper.mux_dex_candidates(bigint[])'::regprocedure
  ) INTO v_definition;

  v_count := (
    pg_catalog.length(v_definition) -
    pg_catalog.length(pg_catalog.replace(v_definition, v_old, ''))
  ) / pg_catalog.length(v_old);

  IF v_count <> 2 THEN
    RAISE EXCEPTION 'dex_entry_price_upper_bound_anchor_count_%', v_count;
  END IF;

  v_definition := pg_catalog.replace(v_definition, v_old, v_new);

  IF pg_catalog.strpos(v_definition, v_old) > 0
     OR (pg_catalog.length(v_definition) -
         pg_catalog.length(pg_catalog.replace(v_definition, v_new, '')))
        / pg_catalog.length(v_new) <> 2 THEN
    RAISE EXCEPTION 'dex_entry_price_upper_bound_replacement_failed';
  END IF;

  EXECUTE v_definition;
END;
$dex_entry_price_range$;

NOTIFY pgrst, 'reload schema';
COMMIT;
