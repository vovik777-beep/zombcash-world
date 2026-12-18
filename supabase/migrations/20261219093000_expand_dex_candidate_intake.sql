-- Expand DEX signal intake while keeping trade-quality and execution safety gates intact.
DO $$
DECLARE
  v_def text;
  v_new text;
BEGIN
  SELECT pg_get_functiondef('public.sniper_live_dex_entry_candidates()'::regprocedure) INTO v_def;
  v_new := v_def;
  IF position('d.observed_at BETWEEN pg_catalog.now()-interval ''45 seconds'' AND pg_catalog.now()' IN v_new)=0
     OR position('d.liquidity_usd>=5000 AND d.volume_h1_usd>=5000' IN v_new)=0
     OR position('LIMIT 20;' IN v_new)=0 THEN
    RAISE EXCEPTION 'Unexpected DEX candidate function definition; refusing partial rewrite';
  END IF;
  v_new := replace(v_new,
    'd.observed_at BETWEEN pg_catalog.now()-interval ''45 seconds'' AND pg_catalog.now()',
    'd.observed_at BETWEEN pg_catalog.now()-interval ''90 seconds'' AND pg_catalog.now()');
  v_new := replace(v_new,
    'd.liquidity_usd>=5000 AND d.volume_h1_usd>=5000',
    'd.liquidity_usd>=3000 AND d.volume_h1_usd>=2500');
  v_new := replace(v_new, 'LIMIT 20;', 'LIMIT 50;');
  EXECUTE v_new;
END $$;
