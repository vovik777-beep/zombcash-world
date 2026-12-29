-- Risk-exposure guard on the existing, pre-signing BUY attribution checkpoint.
-- No change to lot, global slots, market/Mayhem/LP/vertical gates, SELL or manual orders.
CREATE OR REPLACE FUNCTION public.sniper_live_order_set_source_attribution(p_order_id uuid, p_source_attribution jsonb)
 RETURNS boolean
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE
  v_order sniper.live_orders%rowtype;
  v_strategy text;
  v_lane text;
  v_exposure integer;
  v_creator text;
  v_quality record;
  v_market jsonb;
  v_snapshot jsonb;
  v_attribution jsonb;
BEGIN
  IF p_order_id IS NULL OR p_source_attribution IS NULL
     OR pg_catalog.jsonb_typeof(p_source_attribution) <> 'object'
     OR pg_catalog.pg_column_size(p_source_attribution) > 16384 THEN
    RAISE EXCEPTION 'invalid_live_source_attribution';
  END IF;
  SELECT * INTO v_order FROM sniper.live_orders WHERE id=p_order_id FOR UPDATE;
  IF NOT FOUND OR v_order.status <> 'prepared' OR v_order.side <> 'buy' THEN RETURN false; END IF;

  v_strategy := p_source_attribution->>'strategy';
  v_lane := CASE v_strategy WHEN 'pre_launch_entry' THEN 'prelaunch'
              WHEN 'dex' THEN 'jupiter' ELSE v_strategy END;
  IF v_lane IN ('prelaunch','first_launch','jupiter','boost_listing','pump')
     AND p_source_attribution #>> '{entry_risk_budget,lane}' = v_lane
     AND p_source_attribution #>> '{entry_risk_budget,max_parallel}' = '2'
     AND p_source_attribution #>> '{entry_risk_budget,basis}' IN ('route','first_launch_pair','prelaunch_source') THEN
    -- All workers share this transaction-scoped account/lane lock. Count a
    -- mint once even when a fill and its entry order overlap in accounting.
    PERFORM pg_catalog.pg_advisory_xact_lock(
      pg_catalog.hashtextextended('sniper-profitability:'||v_order.telegram_id::text||':'||v_lane,0)
    );
    SELECT count(*)::integer INTO v_exposure FROM (
      SELECT p.mint
      FROM sniper.positions p
      WHERE p.telegram_id=v_order.telegram_id
        AND p.status IN ('buy_pending','open','sell_pending')
        AND coalesce(p.source_attribution->>'strategy',p.history_entry_strategy)=v_strategy
      UNION
      SELECT o.mint
      FROM sniper.live_orders o
      WHERE o.telegram_id=v_order.telegram_id AND o.id<>v_order.id AND o.side='buy'
        AND o.source_attribution->>'strategy'=v_strategy
        AND (o.status IN ('prepared','broadcasting','submitted','unknown')
             OR (o.status='confirmed' AND NOT EXISTS (
               SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id
             )))
    ) exposed;
    IF v_exposure>=2 THEN RAISE EXCEPTION 'live_profitability_lane_capacity'; END IF;
  END IF;

  v_attribution := p_source_attribution;
  -- Observe only the data known at order preparation. Unknown/unobserved
  -- fields remain null, never a synthetic zero. The existing JSON ledger
  -- stores one compact snapshot per admitted order, no new market-wide table.
  IF v_strategy IN ('pre_launch_entry','first_launch','dex','boost_listing','pump') THEN
    BEGIN
    SELECT l.creator INTO v_creator FROM sniper.launches l WHERE l.mint=v_order.mint;
    v_creator := coalesce(v_creator,nullif(p_source_attribution->>'creator',''));
    SELECT * INTO v_quality
      FROM sniper.live_entry_flow_quality_v2(v_order.mint,v_creator,v_order.created_at);
    SELECT jsonb_strip_nulls(jsonb_build_object(
      'last_seen_at',d.last_seen_at,
      'liquidity_observed_at',d.liquidity_observed_at,
      'liquidity_usd',CASE WHEN d.liquidity_observed_at BETWEEN v_order.created_at-interval '180 seconds' AND v_order.created_at
                          THEN d.liquidity_usd END,
      'market_cap_usd',CASE WHEN 'market_cap_usd'=ANY(d.market_observed_fields) THEN d.market_cap_usd END,
      'buys_m5',CASE WHEN 'buys_m5'=ANY(d.market_observed_fields) THEN d.buys_m5 END,
      'sells_m5',CASE WHEN 'sells_m5'=ANY(d.market_observed_fields) THEN d.sells_m5 END,
      'change_m5_pct',CASE WHEN 'change_m5_pct'=ANY(d.market_observed_fields) THEN d.change_m5_pct END,
      'volume_m5_usd',CASE WHEN 'volume_m5_usd'=ANY(d.market_observed_fields) THEN d.volume_m5_usd END
    )) INTO v_market
      FROM public.sniper_discovery_candidates d
      WHERE d.mint=v_order.mint
        AND d.last_seen_at BETWEEN v_order.created_at-interval '180 seconds' AND v_order.created_at
      ORDER BY d.last_seen_at DESC LIMIT 1;
    v_snapshot := jsonb_strip_nulls(jsonb_build_object(
      'as_of',v_order.created_at,
      'creator_known',v_creator IS NOT NULL,
      'flow_5s',CASE WHEN v_quality.latest_trade_at IS NOT NULL THEN jsonb_build_object(
         'independent_buyers',CASE WHEN v_creator IS NOT NULL THEN v_quality.independent_buyers_5s END,
         'buy_sol_3s',CASE WHEN v_creator IS NOT NULL THEN v_quality.independent_buy_sol_3s END,
         'buy_sol_5s',CASE WHEN v_creator IS NOT NULL THEN v_quality.independent_buy_sol_5s END,
         'sell_sol_5s',v_quality.sell_sol_5s,
         'top_wallet_share',CASE WHEN v_creator IS NOT NULL THEN v_quality.top_wallet_share END,
         'latest_trade_at',v_quality.latest_trade_at,'latest_trade_side',v_quality.latest_trade_side)
       END,
      'market',v_market
    ));
    IF pg_catalog.pg_column_size(v_attribution||jsonb_build_object('entry_market_snapshot',v_snapshot))<=16384 THEN
      v_attribution := v_attribution||jsonb_build_object('entry_market_snapshot',v_snapshot);
    END IF;
    EXCEPTION WHEN OTHERS THEN
      -- Optional analytics must not disable otherwise valid LIVE entries.
      -- Preserve the risk check above and the original attribution.
      v_attribution := p_source_attribution||jsonb_build_object('entry_market_snapshot_status','unavailable');
      IF pg_catalog.pg_column_size(v_attribution)>16384 THEN v_attribution := p_source_attribution; END IF;
    END;
  END IF;
  UPDATE sniper.live_orders
     SET source_attribution=v_attribution, updated_at=pg_catalog.now()
   WHERE id=p_order_id AND status='prepared' AND side='buy';
  RETURN FOUND;
END;
$function$;

-- Drop stale, future-dated, unsigned or invalid market ticks from the existing
-- bounded exit momentum call. Missing evidence does not create an early SELL.
CREATE OR REPLACE FUNCTION public.sniper_live_exit_momentum(p_mints text[])
 RETURNS TABLE(mint text, buy_count bigint, unique_buyers bigint, sell_count bigint, buy_sol numeric, sell_sol numeric, first_price_sol numeric, last_price_sol numeric)
 LANGUAGE sql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
  WITH requested AS MATERIALIZED (
    SELECT DISTINCT unnest(coalesce(p_mints, ARRAY[]::text[])) AS mint LIMIT 100
  ), recent AS MATERIALIZED (
    SELECT t.mint, lower(t.side) AS side, t.trader,t.sol_amount,t.price_sol,t.event_at,t.id
    FROM sniper.token_trades t JOIN requested r ON r.mint=t.mint
    WHERE t.event_at BETWEEN statement_timestamp()-interval '30 seconds' AND statement_timestamp()
      AND t.received_at BETWEEN statement_timestamp()-interval '30 seconds' AND statement_timestamp()
      AND t.signature IS NOT NULL AND nullif(t.trader,'') IS NOT NULL
      AND t.price_sol>0 AND t.sol_amount>0 AND t.token_amount>0
      AND lower(t.side) IN ('buy','sell')
  ), aggregated AS (
    SELECT mint,
      count(*) FILTER (WHERE side='buy') AS buy_count,
      count(DISTINCT trader) FILTER (WHERE side='buy') AS unique_buyers,
      count(*) FILTER (WHERE side='sell') AS sell_count,
      coalesce(sum(sol_amount) FILTER (WHERE side='buy'),0) AS buy_sol,
      coalesce(sum(sol_amount) FILTER (WHERE side='sell'),0) AS sell_sol,
      (array_agg(price_sol ORDER BY event_at,id))[1] AS first_price_sol,
      (array_agg(price_sol ORDER BY event_at DESC,id DESC))[1] AS last_price_sol
    FROM recent GROUP BY mint
  )
  SELECT r.mint,coalesce(a.buy_count,0),coalesce(a.unique_buyers,0),coalesce(a.sell_count,0),
         coalesce(a.buy_sol,0),coalesce(a.sell_sol,0),a.first_price_sol,a.last_price_sol
  FROM requested r LEFT JOIN aggregated a USING(mint);
$function$;
