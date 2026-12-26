-- Let a single substantial non-creator BUY qualify as an early ramp signal.
-- Preserve the existing net-buy, freshness, price-phase, LP and VerticalGuard checks.
BEGIN;
SET LOCAL lock_timeout='3s';
SET LOCAL statement_timeout='20s';

DO $dex_single_buyer$
DECLARE
  v_def text;
  v_new text;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_live_dex_entry_candidates()'::pg_catalog.regprocedure
  ) INTO v_def;

  IF pg_catalog.strpos(v_def, 'WHERE f.buyers>=2') = 0
     OR pg_catalog.strpos(v_def, 'AND f.top_buy<=0.80*f.buy_sol') = 0
     OR pg_catalog.strpos(v_def, 'AND d.buyers>=greatest(2,coalesce(s.min_buy_count,1))') = 0
     OR pg_catalog.strpos(v_def, 'AND f.buy_sol>=greatest(0.01::numeric,1.25*f.sell_sol)') = 0
     OR pg_catalog.strpos(v_def, 'AND f.last_at>=pg_catalog.now()-interval ''10 seconds''') = 0 THEN
    RAISE EXCEPTION 'Unexpected DEX candidate definition; refusing single-buyer relaxation';
  END IF;

  v_new := pg_catalog.replace(v_def, 'WHERE f.buyers>=2', 'WHERE f.buyers>=1');
  v_new := pg_catalog.replace(
    v_new,
    'AND f.top_buy<=0.80*f.buy_sol',
    'AND (f.buyers=1 OR f.top_buy<=0.80*f.buy_sol)'
  );
  v_new := pg_catalog.replace(
    v_new,
    'AND d.buyers>=greatest(2,coalesce(s.min_buy_count,1))',
    'AND d.buyers>=greatest(1,coalesce(s.min_buy_count,1))'
  );

  IF v_new = v_def
     OR pg_catalog.strpos(v_new, 'WHERE f.buyers>=1') = 0
     OR pg_catalog.strpos(v_new, 'AND (f.buyers=1 OR f.top_buy<=0.80*f.buy_sol)') = 0
     OR pg_catalog.strpos(v_new, 'AND d.buyers>=greatest(1,coalesce(s.min_buy_count,1))') = 0
     OR pg_catalog.strpos(v_new, 'AND f.buy_sol>=greatest(0.01::numeric,1.25*f.sell_sol)') = 0
     OR pg_catalog.strpos(v_new, 'AND f.last_at>=pg_catalog.now()-interval ''10 seconds''') = 0
     OR pg_catalog.strpos(v_new, 'f.last_price BETWEEN f.initial_buy_price*1.002 AND f.initial_buy_price*1.20') = 0 THEN
    RAISE EXCEPTION 'DEX single-buyer update failed validation';
  END IF;

  EXECUTE v_new;
END
$dex_single_buyer$;

COMMIT;
