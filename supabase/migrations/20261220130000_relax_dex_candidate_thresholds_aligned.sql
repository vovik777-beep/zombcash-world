-- Relax DEX candidate thresholds while keeping the candidate and final DEX BUY
-- authorization on the same SQL predicate (sniper_live_dex_entry_allowed_v2).
-- The shared order-prepare market check remains untouched: it still requires a
-- fresh independent BUY within 5 seconds and retains its sell-pressure guard.
DO $$
DECLARE
  v_def text;
  v_new text;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_live_dex_entry_candidates()'::pg_catalog.regprocedure
  ) INTO v_def;

  IF pg_catalog.position('d.liquidity_usd >= 3000' IN v_def)=0
     OR pg_catalog.position('d.volume_h1_usd >= 2500' IN v_def)=0
     OR pg_catalog.position('d.change_m5_pct BETWEEN 0.5 AND 12' IN v_def)=0
     OR pg_catalog.position('f.buy_sol>=greatest(0.03::numeric,f.sell_sol)' IN v_def)=0
     OR pg_catalog.position('f.last_price BETWEEN f.initial_buy_price*1.015 AND f.initial_buy_price*1.12' IN v_def)=0
     OR pg_catalog.position('public.sniper_live_dex_entry_candidates()' IN
          pg_catalog.pg_get_functiondef('public.sniper_live_dex_entry_allowed_v2(bigint,text,numeric)'::pg_catalog.regprocedure))=0
     OR pg_catalog.position('public.sniper_live_dex_entry_allowed_v2' IN
          pg_catalog.pg_get_functiondef('public.sniper_live_dex_order_prepare(bigint,uuid,text,text,numeric,text)'::pg_catalog.regprocedure))=0 THEN
    RAISE EXCEPTION 'Unexpected DEX entry function definitions; refusing threshold rewrite';
  END IF;

  v_new := v_def;
  v_new := pg_catalog.replace(v_new,
    'd.liquidity_usd >= 3000', 'd.liquidity_usd >= 2000');
  v_new := pg_catalog.replace(v_new,
    'd.volume_h1_usd >= 2500', 'd.volume_h1_usd >= 1500');
  v_new := pg_catalog.replace(v_new,
    'd.change_m5_pct BETWEEN 0.5 AND 12', 'd.change_m5_pct BETWEEN 0.3 AND 12');
  -- Keep >=1.5x buy/sell so candidates cannot pass a weaker ratio than the
  -- final shared order-prepare sell-pressure check.
  v_new := pg_catalog.replace(v_new,
    'f.buy_sol>=greatest(0.03::numeric,f.sell_sol)',
    'f.buy_sol>=greatest(0.02::numeric,1.5*f.sell_sol)');
  -- Trending lane gets a lower impulse threshold, while retaining the same
  -- 1.5x buy/sell confirmation and 12% upper impulse ceiling.
  v_new := pg_catalog.replace(v_new,
    'f.last_price BETWEEN f.initial_buy_price*1.015 AND f.initial_buy_price*1.12',
    'f.last_price BETWEEN f.initial_buy_price*1.008 AND f.initial_buy_price*1.12');

  IF v_new=v_def
     OR pg_catalog.position('d.liquidity_usd >= 2000' IN v_new)=0
     OR pg_catalog.position('d.volume_h1_usd >= 1500' IN v_new)=0
     OR pg_catalog.position('d.change_m5_pct BETWEEN 0.3 AND 12' IN v_new)=0
     OR pg_catalog.position('f.buy_sol>=greatest(0.02::numeric,1.5*f.sell_sol)' IN v_new)=0
     OR pg_catalog.position('f.initial_buy_price*1.008' IN v_new)=0 THEN
    RAISE EXCEPTION 'DEX threshold rewrite did not produce the expected definition';
  END IF;

  EXECUTE v_new;
END
$$;
