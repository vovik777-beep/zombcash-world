-- Restore the original strict DEX discovery thresholds after the expanded intake trial.
-- The Python scanner is also narrowed to 25 candidates and a 60s active scan cadence.
-- Final on-chain/live-entry safety gates are intentionally unchanged.
DO $$
DECLARE
  v_def text;
  v_new text;
BEGIN
  SELECT pg_get_functiondef('public.sniper_live_dex_entry_candidates()'::regprocedure) INTO v_def;
  v_new := v_def;
  IF position('d.observed_at BETWEEN pg_catalog.now()-interval ''90 seconds'' AND pg_catalog.now()' IN v_new)=0
     OR position('d.liquidity_usd>=3000 AND d.volume_h1_usd>=2500' IN v_new)=0
     OR position('LIMIT 50;' IN v_new)=0 THEN
    RAISE EXCEPTION 'Unexpected DEX candidate function definition; refusing strict-filter restore';
  END IF;
  v_new := replace(v_new,
    'd.observed_at BETWEEN pg_catalog.now()-interval ''90 seconds'' AND pg_catalog.now()',
    'd.observed_at BETWEEN pg_catalog.now()-interval ''45 seconds'' AND pg_catalog.now()');
  v_new := replace(v_new,
    'd.liquidity_usd>=3000 AND d.volume_h1_usd>=2500',
    'd.liquidity_usd>=5000 AND d.volume_h1_usd>=5000');
  v_new := replace(v_new, 'LIMIT 50;', 'LIMIT 20;');
  EXECUTE v_new;
END $$;

DO $$
DECLARE
  v_def text;
  v_new text;
BEGIN
  SELECT pg_get_functiondef('public.sniper_dex_signal_upsert_batch(jsonb)'::regprocedure) INTO v_def;
  v_new := v_def;
  IF position('x.liquidity_usd>=3000 AND x.volume_h1_usd>=2500' IN v_new)=0
     OR position('x.buys_m5>=2 AND x.sells_m5>=0' IN v_new)=0
     OR position('x.buys_m5>=1.0*greatest(1,x.sells_m5)' IN v_new)=0 THEN
    RAISE EXCEPTION 'Unexpected DEX signal upsert function; refusing strict-filter restore';
  END IF;
  v_new := replace(v_new,
    'x.liquidity_usd>=3000 AND x.volume_h1_usd>=2500',
    'x.liquidity_usd>=5000 AND x.volume_h1_usd>=5000');
  v_new := replace(v_new,
    'x.buys_m5>=2 AND x.sells_m5>=0',
    'x.buys_m5>=3 AND x.sells_m5>=0');
  v_new := replace(v_new,
    'x.buys_m5>=1.0*greatest(1,x.sells_m5)',
    'x.buys_m5>=1.2*greatest(1,x.sells_m5)');
  EXECUTE v_new;
END $$;
