-- Persist the DexScreener market-cap estimate with each fresh DEX observation
-- and copy it into the live position entry snapshot. FDV is deliberately not
-- substituted for market cap. Existing historical NULL snapshots remain NULL.

ALTER TABLE sniper.dex_signal_observations
  ADD COLUMN IF NOT EXISTS market_cap_usd numeric;

CREATE OR REPLACE FUNCTION public.sniper_dex_signal_upsert_batch(p_rows jsonb)
RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE n integer;
BEGIN
  IF jsonb_typeof(p_rows) IS DISTINCT FROM 'array' OR jsonb_array_length(p_rows)>25 THEN
    RAISE EXCEPTION 'invalid_dex_signal_batch';
  END IF;
  INSERT INTO sniper.dex_signal_observations(
    mint,pair_address,dex_id,quote_mint,liquidity_usd,volume_h1_usd,
    buys_m5,sells_m5,change_m5_pct,market_cap_usd,observed_at
  )
  SELECT DISTINCT ON (x.mint)
    x.mint,x.pair_address,x.dex_id,x.quote_mint,x.liquidity_usd,x.volume_h1_usd,
    x.buys_m5,x.sells_m5,x.change_m5_pct,x.market_cap_usd,pg_catalog.now()
  FROM jsonb_to_recordset(p_rows) AS x(
    mint text,pair_address text,dex_id text,quote_mint text,liquidity_usd numeric,
    volume_h1_usd numeric,buys_m5 integer,sells_m5 integer,change_m5_pct numeric,
    market_cap_usd numeric
  )
  WHERE x.mint ~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'
    AND x.pair_address ~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'
    AND x.mint IS DISTINCT FROM x.quote_mint
    AND x.dex_id IN ('raydium','orca','meteora','pumpswap','pump-amm')
    AND x.quote_mint IN (
      'So11111111111111111111111111111111111111112',
      'EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v'
    )
    AND x.liquidity_usd>=3000
    AND x.volume_h1_usd>=2500
    AND x.buys_m5>=2
    AND x.sells_m5>=0
    AND x.buys_m5>=greatest(1,x.sells_m5)
    AND x.change_m5_pct BETWEEN 0.5 AND 12
  ORDER BY x.mint,x.liquidity_usd DESC
  ON CONFLICT(mint) DO UPDATE SET
    pair_address=EXCLUDED.pair_address,
    dex_id=EXCLUDED.dex_id,
    quote_mint=EXCLUDED.quote_mint,
    liquidity_usd=EXCLUDED.liquidity_usd,
    volume_h1_usd=EXCLUDED.volume_h1_usd,
    buys_m5=EXCLUDED.buys_m5,
    sells_m5=EXCLUDED.sells_m5,
    change_m5_pct=EXCLUDED.change_m5_pct,
    market_cap_usd=EXCLUDED.market_cap_usd,
    observed_at=EXCLUDED.observed_at;
  GET DIAGNOSTICS n=ROW_COUNT;
  DELETE FROM sniper.dex_signal_observations
  WHERE observed_at<pg_catalog.now()-interval '10 minutes';
  RETURN n;
END $function$;

CREATE OR REPLACE FUNCTION sniper.capture_dex_entry_snapshot()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_market_cap_sol numeric;
  v_market_cap_usd numeric;
  v_sol_usd numeric;
  v_liquidity_usd numeric;
  v_entry_at timestamptz;
BEGIN
  IF NEW.entry_order_id IS NULL THEN RETURN NEW; END IF;
  v_entry_at := coalesce(NEW.opened_at, pg_catalog.now());

  SELECT d.market_cap_usd,d.liquidity_usd
    INTO v_market_cap_usd,v_liquidity_usd
  FROM sniper.dex_signal_observations d
  WHERE d.mint=NEW.mint
    AND d.observed_at BETWEEN v_entry_at-interval '90 seconds' AND v_entry_at+interval '5 seconds'
  ORDER BY abs(extract(epoch FROM (d.observed_at-v_entry_at))),d.observed_at DESC
  LIMIT 1;

  IF v_market_cap_usd IS NULL THEN
    SELECT t.market_cap_sol INTO v_market_cap_sol
    FROM sniper.token_trades t
    WHERE t.mint=NEW.mint AND lower(t.side)='buy' AND t.market_cap_sol>0
      AND t.event_at BETWEEN v_entry_at-interval '15 seconds' AND v_entry_at+interval '2 seconds'
    ORDER BY abs(extract(epoch FROM (t.event_at-v_entry_at))),t.received_at DESC,t.id DESC
    LIMIT 1;

    SELECT s.price_usd INTO v_sol_usd
    FROM sniper.sol_usd_price s
    WHERE s.price_usd>0 AND s.updated_at<=v_entry_at+interval '5 seconds'
    ORDER BY s.updated_at DESC LIMIT 1;

    IF v_market_cap_sol>0 AND v_sol_usd>0 THEN
      v_market_cap_usd:=v_market_cap_sol*v_sol_usd;
    END IF;
  END IF;

  NEW.entry_market_cap_usd:=v_market_cap_usd;
  NEW.entry_liquidity_usd:=v_liquidity_usd;
  NEW.entry_fee_sol:=coalesce(NEW.total_fees_sol,0);
  NEW.entry_cost_sol:=coalesce(NEW.initial_invested_sol,NEW.invested_sol,0)
                      +coalesce(NEW.total_fees_sol,0);
  NEW.entry_snapshot_at:=v_entry_at;
  RETURN NEW;
END;
$function$;

-- Adding market_cap_usd to d.* introduces a duplicate name in the candidate
-- CTE (which also computes a trade-derived fallback). Keep the two sources
-- distinct and prefer DexScreener's direct estimate for ranking.
DO $$
DECLARE v text;
BEGIN
  SELECT pg_get_functiondef('public.sniper_live_dex_entry_candidates()'::regprocedure) INTO v;
  IF position('AS market_cap_usd' in v)=0 OR position('d.market_cap_usd BETWEEN 100000 AND 150000' in v)=0 THEN
    RAISE EXCEPTION 'unexpected_dex_candidate_function_shape';
  END IF;
  v:=replace(v,'AS market_cap_usd','AS trade_market_cap_usd');
  v:=replace(v,'d.market_cap_usd BETWEEN 100000 AND 150000',
               'coalesce(d.market_cap_usd,d.trade_market_cap_usd) BETWEEN 100000 AND 150000');
  EXECUTE v;
END $$;
