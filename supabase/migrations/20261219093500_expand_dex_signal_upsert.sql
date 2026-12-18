-- Widen DexScreener signal intake; execution-side wallet/flow checks remain unchanged.
DO $$
DECLARE v_def text; v_new text;
BEGIN
  SELECT pg_get_functiondef('public.sniper_dex_signal_upsert_batch(jsonb)'::regprocedure) INTO v_def;
  v_new := v_def;
  IF position('jsonb_array_length(p_rows)>25' IN v_new)=0
     OR position('x.liquidity_usd>=5000 AND x.volume_h1_usd>=5000' IN v_new)=0
     OR position('x.buys_m5>=3 AND x.sells_m5>=0' IN v_new)=0
     OR position('x.buys_m5>=1.2*greatest(1,x.sells_m5)' IN v_new)=0 THEN
    RAISE EXCEPTION 'Unexpected DEX signal upsert function; refusing partial rewrite';
  END IF;
  v_new := replace(v_new,
    'x.liquidity_usd>=5000 AND x.volume_h1_usd>=5000',
    'x.liquidity_usd>=3000 AND x.volume_h1_usd>=2500');
  v_new := replace(v_new,
    'x.buys_m5>=3 AND x.sells_m5>=0',
    'x.buys_m5>=2 AND x.sells_m5>=0');
  v_new := replace(v_new,
    'x.buys_m5>=1.2*greatest(1,x.sells_m5)',
    'x.buys_m5>=1.0*greatest(1,x.sells_m5)');
  EXECUTE v_new;
END $$;
