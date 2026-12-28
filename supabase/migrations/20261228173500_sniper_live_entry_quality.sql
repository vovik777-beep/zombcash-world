-- Conservative entry quality tightening; no changes to LIVE sizing, stop settings,
-- source toggles, retention, or order routes. Fail atomically on definition drift.
-- Only trades actually observed by the decision time, using the existing bounded tape.
-- One token_trades row per signature is enforced by the existing unique index.
CREATE OR REPLACE FUNCTION sniper.live_entry_flow_quality(
  p_mint text, p_creator text, p_check_at timestamptz
)
RETURNS TABLE(independent_buyers_5s integer, independent_buy_sol_3s numeric,
              independent_buy_sol_5s numeric, sell_sol_5s numeric, top_wallet_share numeric)
LANGUAGE sql STABLE SET search_path TO ''
AS $quality$
  WITH recent AS MATERIALIZED (
    SELECT t.trader, t.side, t.sol_amount, t.event_at
    FROM sniper.token_trades t
    WHERE t.mint=p_mint
      AND t.event_at BETWEEN p_check_at-interval '5 seconds' AND p_check_at
      AND t.received_at BETWEEN p_check_at-interval '5 seconds' AND p_check_at
      AND t.price_sol>0 AND t.sol_amount>0 AND t.token_amount>0
      AND t.signature IS NOT NULL
  ), wallets AS (
    SELECT r.trader,sum(r.sol_amount) AS buy_sol,
           coalesce(sum(r.sol_amount) FILTER (WHERE r.event_at>=p_check_at-interval '3 seconds'),0) AS recent_sol
    FROM recent r
    WHERE r.side='buy' AND r.trader IS NOT NULL AND r.trader<>''
      AND r.trader IS DISTINCT FROM p_creator
    GROUP BY r.trader
    HAVING sum(r.sol_amount)>=0.001
  )
  SELECT count(*)::integer, coalesce(sum(w.recent_sol),0),
         coalesce(sum(w.buy_sol),0),
         (SELECT coalesce(sum(r.sol_amount),0) FROM recent r WHERE r.side='sell'),
         coalesce(max(w.buy_sol)/nullif(sum(w.buy_sol),0),1)
  FROM wallets w;
$quality$;
REVOKE ALL ON FUNCTION sniper.live_entry_flow_quality(text,text,timestamptz) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION sniper.live_entry_flow_quality(text,text,timestamptz) TO service_role;

DO $migration$
DECLARE v_def text;
BEGIN
  SELECT pg_catalog.pg_get_functiondef('sniper.first_launch_buy_candidates()'::pg_catalog.regprocedure) INTO v_def;
  IF (length(v_def)-length(replace(v_def,$old$) concentration
  WHERE sniper.first_buy_only_active()$old$,'')))<>length($old$) concentration
  WHERE sniper.first_buy_only_active()$old$) THEN
    RAISE EXCEPTION 'entry quality migration anchor mismatch: sniper.first_launch_buy_candidates()';
  END IF;
  v_def:=replace(v_def,$old$) concentration
  WHERE sniper.first_buy_only_active()$old$,$new$) concentration
  CROSS JOIN LATERAL sniper.live_entry_flow_quality(f.mint,l.creator,pg_catalog.clock_timestamp()) quality
  WHERE sniper.first_buy_only_active()$new$);
  IF (length(v_def)-length(replace(v_def,$old$    AND concentration.max_buy_share <= 0.50$old$,'')))<>length($old$    AND concentration.max_buy_share <= 0.50$old$) THEN
    RAISE EXCEPTION 'entry quality migration anchor mismatch: sniper.first_launch_buy_candidates()';
  END IF;
  v_def:=replace(v_def,$old$    AND concentration.max_buy_share <= 0.50$old$,$new$    AND concentration.max_buy_share <= 0.50
    AND quality.independent_buyers_5s >= 2
    AND quality.independent_buy_sol_5s > quality.sell_sol_5s
    AND quality.top_wallet_share <= 0.70$new$);
  EXECUTE v_def;
  SELECT pg_catalog.pg_get_functiondef('public.sniper_pre_launch_ready_targets(integer)'::pg_catalog.regprocedure) INTO v_def;
  IF (length(v_def)-length(replace(v_def,$old$CROSS JOIN LATERAL sniper.pre_launch_market_signal(e.mint,e.creator,statement_timestamp()) s
    WHERE s.independent_buyers_5s >= 2 AND s.independent_buy_sol_3s >= 0.1$old$,'')))<>length($old$CROSS JOIN LATERAL sniper.pre_launch_market_signal(e.mint,e.creator,statement_timestamp()) s
    WHERE s.independent_buyers_5s >= 2 AND s.independent_buy_sol_3s >= 0.1$old$) THEN
    RAISE EXCEPTION 'entry quality migration anchor mismatch: public.sniper_pre_launch_ready_targets(integer)';
  END IF;
  v_def:=replace(v_def,$old$CROSS JOIN LATERAL sniper.pre_launch_market_signal(e.mint,e.creator,statement_timestamp()) s
    WHERE s.independent_buyers_5s >= 2 AND s.independent_buy_sol_3s >= 0.1$old$,$new$CROSS JOIN LATERAL sniper.live_entry_flow_quality(e.mint,e.creator,statement_timestamp()) s
    WHERE s.independent_buyers_5s >= 2 AND s.independent_buy_sol_3s >= 0.1
      AND s.top_wallet_share <= 0.70$new$);
  EXECUTE v_def;
  SELECT pg_catalog.pg_get_functiondef('public.sniper_live_pre_launch_order_prepare(bigint,uuid,text,numeric)'::pg_catalog.regprocedure) INTO v_def;
  IF (length(v_def)-length(replace(v_def,$old$  v_independent_buy_sol numeric;$old$,'')))<>length($old$  v_independent_buy_sol numeric;$old$) THEN
    RAISE EXCEPTION 'entry quality migration anchor mismatch: public.sniper_live_pre_launch_order_prepare(bigint,uuid,text,numeric)';
  END IF;
  v_def:=replace(v_def,$old$  v_independent_buy_sol numeric;$old$,$new$  v_independent_buy_sol numeric;
  v_top_wallet_share numeric;$new$);
  IF (length(v_def)-length(replace(v_def,$old$  -- Last-moment Pre-Launch gate: three distinct non-creator BUY wallets
  -- in five seconds AND at least 1 SOL of their BUY volume in three seconds.
  v_check_at := clock_timestamp();
  SELECT
    count(DISTINCT t.trader)::integer,
    coalesce(sum(t.sol_amount),0)
  INTO v_independent_buyers, v_independent_buy_sol
  FROM sniper.token_trades t
  WHERE t.mint = p_mint
    AND t.side = 'buy'
    AND t.trader IS NOT NULL
    AND t.trader <> ''
    AND t.trader IS DISTINCT FROM v_create.creator
    AND t.event_at BETWEEN v_check_at - interval '5 seconds' AND v_check_at
    AND t.received_at BETWEEN v_check_at - interval '5 seconds' AND v_check_at + interval '2 seconds'
    AND t.price_sol > 0
    AND t.sol_amount > 0
    AND t.token_amount > 0;

  IF coalesce(v_independent_buyers,0) < 2 THEN
    RAISE EXCEPTION 'pre_launch_insufficient_independent_buyers:%,required:2,window_seconds:5',
      coalesce(v_independent_buyers,0);
  END IF;

  SELECT coalesce(sum(t.sol_amount),0)
    INTO v_independent_buy_sol
  FROM sniper.token_trades t
  WHERE t.mint = p_mint
    AND t.side = 'buy'
    AND t.trader IS NOT NULL
    AND t.trader <> ''
    AND t.trader IS DISTINCT FROM v_create.creator
    AND t.event_at BETWEEN v_check_at - interval '3 seconds' AND v_check_at
    AND t.received_at BETWEEN v_check_at - interval '5 seconds' AND v_check_at + interval '2 seconds'
    AND t.price_sol > 0
    AND t.sol_amount > 0
    AND t.token_amount > 0;

  IF coalesce(v_independent_buy_sol,0) < 0.1 THEN
    RAISE EXCEPTION 'pre_launch_insufficient_buy_volume_3s:%,required:0.1_SOL,window_seconds:3',
      coalesce(v_independent_buy_sol,0);
  END IF;

$old$,'')))<>length($old$  -- Last-moment Pre-Launch gate: three distinct non-creator BUY wallets
  -- in five seconds AND at least 1 SOL of their BUY volume in three seconds.
  v_check_at := clock_timestamp();
  SELECT
    count(DISTINCT t.trader)::integer,
    coalesce(sum(t.sol_amount),0)
  INTO v_independent_buyers, v_independent_buy_sol
  FROM sniper.token_trades t
  WHERE t.mint = p_mint
    AND t.side = 'buy'
    AND t.trader IS NOT NULL
    AND t.trader <> ''
    AND t.trader IS DISTINCT FROM v_create.creator
    AND t.event_at BETWEEN v_check_at - interval '5 seconds' AND v_check_at
    AND t.received_at BETWEEN v_check_at - interval '5 seconds' AND v_check_at + interval '2 seconds'
    AND t.price_sol > 0
    AND t.sol_amount > 0
    AND t.token_amount > 0;

  IF coalesce(v_independent_buyers,0) < 2 THEN
    RAISE EXCEPTION 'pre_launch_insufficient_independent_buyers:%,required:2,window_seconds:5',
      coalesce(v_independent_buyers,0);
  END IF;

  SELECT coalesce(sum(t.sol_amount),0)
    INTO v_independent_buy_sol
  FROM sniper.token_trades t
  WHERE t.mint = p_mint
    AND t.side = 'buy'
    AND t.trader IS NOT NULL
    AND t.trader <> ''
    AND t.trader IS DISTINCT FROM v_create.creator
    AND t.event_at BETWEEN v_check_at - interval '3 seconds' AND v_check_at
    AND t.received_at BETWEEN v_check_at - interval '5 seconds' AND v_check_at + interval '2 seconds'
    AND t.price_sol > 0
    AND t.sol_amount > 0
    AND t.token_amount > 0;

  IF coalesce(v_independent_buy_sol,0) < 0.1 THEN
    RAISE EXCEPTION 'pre_launch_insufficient_buy_volume_3s:%,required:0.1_SOL,window_seconds:3',
      coalesce(v_independent_buy_sol,0);
  END IF;

$old$) THEN
    RAISE EXCEPTION 'entry quality migration anchor mismatch: public.sniper_live_pre_launch_order_prepare(bigint,uuid,text,numeric)';
  END IF;
  v_def:=replace(v_def,$old$  -- Last-moment Pre-Launch gate: three distinct non-creator BUY wallets
  -- in five seconds AND at least 1 SOL of their BUY volume in three seconds.
  v_check_at := clock_timestamp();
  SELECT
    count(DISTINCT t.trader)::integer,
    coalesce(sum(t.sol_amount),0)
  INTO v_independent_buyers, v_independent_buy_sol
  FROM sniper.token_trades t
  WHERE t.mint = p_mint
    AND t.side = 'buy'
    AND t.trader IS NOT NULL
    AND t.trader <> ''
    AND t.trader IS DISTINCT FROM v_create.creator
    AND t.event_at BETWEEN v_check_at - interval '5 seconds' AND v_check_at
    AND t.received_at BETWEEN v_check_at - interval '5 seconds' AND v_check_at + interval '2 seconds'
    AND t.price_sol > 0
    AND t.sol_amount > 0
    AND t.token_amount > 0;

  IF coalesce(v_independent_buyers,0) < 2 THEN
    RAISE EXCEPTION 'pre_launch_insufficient_independent_buyers:%,required:2,window_seconds:5',
      coalesce(v_independent_buyers,0);
  END IF;

  SELECT coalesce(sum(t.sol_amount),0)
    INTO v_independent_buy_sol
  FROM sniper.token_trades t
  WHERE t.mint = p_mint
    AND t.side = 'buy'
    AND t.trader IS NOT NULL
    AND t.trader <> ''
    AND t.trader IS DISTINCT FROM v_create.creator
    AND t.event_at BETWEEN v_check_at - interval '3 seconds' AND v_check_at
    AND t.received_at BETWEEN v_check_at - interval '5 seconds' AND v_check_at + interval '2 seconds'
    AND t.price_sol > 0
    AND t.sol_amount > 0
    AND t.token_amount > 0;

  IF coalesce(v_independent_buy_sol,0) < 0.1 THEN
    RAISE EXCEPTION 'pre_launch_insufficient_buy_volume_3s:%,required:0.1_SOL,window_seconds:3',
      coalesce(v_independent_buy_sol,0);
  END IF;

$old$,$new$  -- Recheck the same tape quality as candidate discovery before preparing a BUY.
  v_check_at := clock_timestamp();
  SELECT q.independent_buyers_5s,q.independent_buy_sol_3s,q.top_wallet_share
    INTO v_independent_buyers,v_independent_buy_sol,v_top_wallet_share
  FROM sniper.live_entry_flow_quality(p_mint,v_create.creator,v_check_at) q;
  IF coalesce(v_independent_buyers,0)<2 THEN
    RAISE EXCEPTION 'pre_launch_insufficient_independent_buyers:%,required:2,window_seconds:5',
      coalesce(v_independent_buyers,0);
  END IF;
  IF coalesce(v_independent_buy_sol,0)<0.1 THEN
    RAISE EXCEPTION 'pre_launch_insufficient_buy_volume_3s:%,required:0.1_SOL,window_seconds:3',
      coalesce(v_independent_buy_sol,0);
  END IF;
  IF coalesce(v_top_wallet_share,1)>0.70 THEN
    RAISE EXCEPTION 'pre_launch_concentrated_buy_volume';
  END IF;

$new$);
  IF (length(v_def)-length(replace(v_def,$old$    'independentBuyVolume3sSol', v_independent_buy_sol,$old$,'')))<>length($old$    'independentBuyVolume3sSol', v_independent_buy_sol,$old$) THEN
    RAISE EXCEPTION 'entry quality migration anchor mismatch: public.sniper_live_pre_launch_order_prepare(bigint,uuid,text,numeric)';
  END IF;
  v_def:=replace(v_def,$old$    'independentBuyVolume3sSol', v_independent_buy_sol,$old$,$new$    'independentBuyVolume3sSol', v_independent_buy_sol,
    'topIndependentWalletShare5s', v_top_wallet_share,$new$);
  EXECUTE v_def;
  SELECT pg_catalog.pg_get_functiondef('public.sniper_live_dex_entry_candidates()'::pg_catalog.regprocedure) INTO v_def;
  IF (length(v_def)-length(replace(v_def,$old$  WHERE f.buyers>=1$old$,'')))<>length($old$  WHERE f.buyers>=1$old$) THEN
    RAISE EXCEPTION 'entry quality migration anchor mismatch: public.sniper_live_dex_entry_candidates()';
  END IF;
  v_def:=replace(v_def,$old$  WHERE f.buyers>=1$old$,$new$  WHERE f.buyers>=2$new$);
  IF (length(v_def)-length(replace(v_def,$old$    AND (f.buyers=1 OR f.top_buy<=0.80*f.buy_sol)$old$,'')))<>length($old$    AND (f.buyers=1 OR f.top_buy<=0.80*f.buy_sol)$old$) THEN
    RAISE EXCEPTION 'entry quality migration anchor mismatch: public.sniper_live_dex_entry_candidates()';
  END IF;
  v_def:=replace(v_def,$old$    AND (f.buyers=1 OR f.top_buy<=0.80*f.buy_sol)$old$,$new$    AND f.top_buy<=0.70*f.buy_sol$new$);
  EXECUTE v_def;
  SELECT pg_catalog.pg_get_functiondef('sniper.legacy_live_entry_candidates_before_first_buy()'::pg_catalog.regprocedure) INTO v_def;
  IF (length(v_def)-length(replace(v_def,$old$  WHERE sig.buyers>=greatest(1,coalesce(e.min_buy_count,1))$old$,'')))<>length($old$  WHERE sig.buyers>=greatest(1,coalesce(e.min_buy_count,1))$old$) THEN
    RAISE EXCEPTION 'entry quality migration anchor mismatch: sniper.legacy_live_entry_candidates_before_first_buy()';
  END IF;
  v_def:=replace(v_def,$old$  WHERE sig.buyers>=greatest(1,coalesce(e.min_buy_count,1))$old$,$new$  WHERE sig.buyers>=greatest(2,coalesce(e.min_buy_count,1))$new$);
  IF (length(v_def)-length(replace(v_def,$old$    AND (sig.buyers=1 OR sig.top_buyer_sol<=0.60*sig.buy_sol)$old$,'')))<>length($old$    AND (sig.buyers=1 OR sig.top_buyer_sol<=0.60*sig.buy_sol)$old$) THEN
    RAISE EXCEPTION 'entry quality migration anchor mismatch: sniper.legacy_live_entry_candidates_before_first_buy()';
  END IF;
  v_def:=replace(v_def,$old$    AND (sig.buyers=1 OR sig.top_buyer_sol<=0.60*sig.buy_sol)$old$,$new$    AND sig.top_buyer_sol<=0.60*sig.buy_sol$new$);
  IF (length(v_def)-length(replace(v_def,$old$  WHERE m.buyers>=greatest(1,coalesce(m.min_buy_count,1))$old$,'')))<>length($old$  WHERE m.buyers>=greatest(1,coalesce(m.min_buy_count,1))$old$) THEN
    RAISE EXCEPTION 'entry quality migration anchor mismatch: sniper.legacy_live_entry_candidates_before_first_buy()';
  END IF;
  v_def:=replace(v_def,$old$  WHERE m.buyers>=greatest(1,coalesce(m.min_buy_count,1))$old$,$new$  WHERE m.buyers>=greatest(2,coalesce(m.min_buy_count,1))$new$);
  IF (length(v_def)-length(replace(v_def,$old$    AND (m.buyers=1 OR m.top_buyer_sol<=0.70*m.buy_sol)$old$,'')))<>length($old$    AND (m.buyers=1 OR m.top_buyer_sol<=0.70*m.buy_sol)$old$) THEN
    RAISE EXCEPTION 'entry quality migration anchor mismatch: sniper.legacy_live_entry_candidates_before_first_buy()';
  END IF;
  v_def:=replace(v_def,$old$    AND (m.buyers=1 OR m.top_buyer_sol<=0.70*m.buy_sol)$old$,$new$    AND m.top_buyer_sol<=0.70*m.buy_sol$new$);
  EXECUTE v_def;
  SELECT pg_catalog.pg_get_functiondef('public.sniper_live_boost_listing_entry_candidates()'::pg_catalog.regprocedure) INTO v_def;
  IF (length(v_def)-length(replace(v_def,$old$  WHERE c.liquidity_usd >= 100$old$,'')))<>length($old$  WHERE c.liquidity_usd >= 100$old$) THEN
    RAISE EXCEPTION 'entry quality migration anchor mismatch: public.sniper_live_boost_listing_entry_candidates()';
  END IF;
  v_def:=replace(v_def,$old$  WHERE c.liquidity_usd >= 100$old$,$new$  WHERE c.liquidity_usd >= 100
    -- Alerts alone are not a buy signal; require recently observed market activity.
    AND c.market_observed_fields @> ARRAY['buys_m5','sells_m5','change_m5_pct','volume_m5_usd']::text[]
    AND c.buys_m5>=2 AND c.sells_m5>=0 AND c.buys_m5>c.sells_m5
    AND c.change_m5_pct>=0 AND c.volume_m5_usd>0$new$);
  EXECUTE v_def;
END;
$migration$;

-- Smoke-test missing evidence without reading or modifying any user's orders.
DO $verify$
DECLARE q record;
BEGIN
  SELECT * INTO q FROM sniper.live_entry_flow_quality(NULL,NULL,statement_timestamp());
  IF q.independent_buyers_5s IS DISTINCT FROM 0
     OR q.independent_buy_sol_3s IS DISTINCT FROM 0::numeric
     OR q.independent_buy_sol_5s IS DISTINCT FROM 0::numeric
     OR q.sell_sol_5s IS DISTINCT FROM 0::numeric
     OR q.top_wallet_share IS DISTINCT FROM 1::numeric THEN
    RAISE EXCEPTION 'missing tape must never pass entry flow quality';
  END IF;
END;
$verify$;
