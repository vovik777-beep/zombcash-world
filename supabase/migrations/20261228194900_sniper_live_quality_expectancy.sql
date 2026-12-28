-- Candidate evidence and adaptive capacity: no increase in lots or configured slots.
CREATE OR REPLACE FUNCTION sniper.live_entry_flow_quality_v2(p_mint text, p_creator text, p_check_at timestamp with time zone)
 RETURNS TABLE(independent_buyers_5s integer, independent_buy_sol_3s numeric, independent_buy_sol_5s numeric, sell_sol_5s numeric, top_wallet_share numeric,latest_trade_at timestamptz,latest_trade_side text,latest_trade_trader text)
 LANGUAGE sql
 STABLE
 SET search_path TO ''
AS $function$
  WITH recent AS MATERIALIZED (
    SELECT t.trader, t.side, t.sol_amount, t.event_at,t.id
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
         coalesce(max(w.buy_sol)/nullif(sum(w.buy_sol),0),1),
         (SELECT r.event_at FROM recent r ORDER BY r.event_at DESC,r.id DESC LIMIT 1),
         (SELECT r.side FROM recent r ORDER BY r.event_at DESC,r.id DESC LIMIT 1),
         (SELECT r.trader FROM recent r ORDER BY r.event_at DESC,r.id DESC LIMIT 1)
  FROM wallets w;
$function$
;
REVOKE ALL ON FUNCTION sniper.live_entry_flow_quality_v2(text,text,timestamptz) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION sniper.live_entry_flow_quality_v2(text,text,timestamptz) TO service_role;

-- Reduce parallel BUY exposure while the recent realized trade ledger is materially negative.
-- Opening-time index permits a bounded 40-row read; SELL and existing orders are not affected.
CREATE OR REPLACE FUNCTION sniper.live_effective_open_limit(p_telegram_id bigint,p_configured integer)
RETURNS integer
LANGUAGE sql STABLE SET search_path TO ''
AS $risk$
  WITH recent AS MATERIALIZED (
    SELECT p.net_pnl_sol,p.initial_invested_sol
    FROM sniper.positions p
    WHERE p.telegram_id=p_telegram_id AND p.status='closed'
      AND p.opened_at>=statement_timestamp()-interval '3 hours'
      AND p.closed_at<=statement_timestamp()
      AND p.net_pnl_sol IS NOT NULL AND p.initial_invested_sol>0
    ORDER BY p.opened_at DESC,p.id DESC LIMIT 40
  )
  SELECT CASE
    WHEN count(*)>=20 AND sum(net_pnl_sol) < -0.05*sum(initial_invested_sol)
      THEN least(p_configured,2)
    ELSE p_configured END
  FROM recent;
$risk$;
REVOKE ALL ON FUNCTION sniper.live_effective_open_limit(bigint,integer) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION sniper.live_effective_open_limit(bigint,integer) TO service_role;

-- Bounded, account-scoped source score. Net trade P&L excludes locked/reclaimable
-- rent; unknown source is unranked. Same-family tags are counted once per position.
CREATE OR REPLACE FUNCTION public.sniper_live_attribution_performance()
RETURNS TABLE(telegram_id bigint,route_scores jsonb,source_scores jsonb,pair_scores jsonb)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO ''
AS $scores$
  WITH users AS MATERIALIZED (
    SELECT s.telegram_id FROM sniper.user_settings s
    WHERE s.enabled AND s.mode='live' AND s.live_armed
  ), recent AS MATERIALIZED (
    SELECT u.telegram_id,p.id,p.net_pnl_sol AS pnl,p.initial_invested_sol AS stake,
      CASE WHEN p.source_attribution->>'strategy'='pre_launch_entry' THEN 'prelaunch'
           WHEN p.source_attribution->>'candidate_feed'='sniper_first_launch_event_candidates' THEN 'first_launch'
           WHEN p.source_attribution->>'candidate_feed'='zombcash_repeat_buy_worker' THEN 'repeat'
           ELSE coalesce(nullif(p.source_attribution->>'execution_route',''),nullif(p.history_entry_strategy,''),'unknown') END AS route,
      CASE WHEN jsonb_typeof(p.source_attribution->'source_keys')='array'
           THEN p.source_attribution->'source_keys' ELSE '[]'::jsonb END AS keys
    FROM users u CROSS JOIN LATERAL (
      SELECT p.id,p.net_pnl_sol,p.initial_invested_sol,p.source_attribution,p.history_entry_strategy
      FROM sniper.positions p WHERE p.telegram_id=u.telegram_id AND p.status='closed'
        AND p.opened_at>=statement_timestamp()-interval '48 hours'
        AND p.closed_at<=statement_timestamp() AND p.net_pnl_sol IS NOT NULL AND p.initial_invested_sol>0
      ORDER BY p.opened_at DESC,p.id DESC LIMIT 500
    ) p
  ), route_rows AS (
    SELECT r.telegram_id,r.route AS key,count(*) AS n,100*sum(r.pnl)/nullif(sum(r.stake),0) AS roi
    FROM recent r GROUP BY 1,2 HAVING count(*)>=10
  ), families AS (
    SELECT DISTINCT r.telegram_id,r.id,r.pnl,r.stake,
      CASE WHEN k.key IN ('gmgn_signal','gmgn_dev_burn','gmgn_volume_burst','telegram:gmgn') THEN 'gmgn_featured_signal'
           WHEN k.key IN ('dex_latest_boost','dex_top_boost') THEN 'dex_boost'
           ELSE k.key END AS key
    FROM recent r CROSS JOIN LATERAL jsonb_array_elements_text(r.keys) k(key)
    WHERE k.key IS NOT NULL AND k.key<>'' AND length(k.key)<=96
  ), source_rows AS (
    SELECT f.telegram_id,f.key,count(*) AS n,100*sum(f.pnl)/nullif(sum(f.stake),0) AS roi
    FROM families f GROUP BY 1,2 HAVING count(*)>=10
  ), pairs AS (
    SELECT r.telegram_id,r.pnl,r.stake,
           (SELECT min(k.key) FROM jsonb_array_elements_text(r.keys) k(key) WHERE k.key LIKE 'launch:%')
           ||'|'||
           (SELECT min(k.key) FROM jsonb_array_elements_text(r.keys) k(key) WHERE k.key LIKE 'trade:%') AS key
    FROM recent r WHERE r.route='first_launch'
  ), pair_rows AS (
    SELECT p.telegram_id,p.key,count(*) AS n,100*sum(p.pnl)/nullif(sum(p.stake),0) AS roi
    FROM pairs p WHERE p.key IS NOT NULL GROUP BY 1,2 HAVING count(*)>=10
  )
  SELECT u.telegram_id,
    coalesce((SELECT jsonb_object_agg(r.key,jsonb_build_array(round(r.roi,3),r.n)) FROM route_rows r WHERE r.telegram_id=u.telegram_id),'{}'::jsonb),
    coalesce((SELECT jsonb_object_agg(r.key,jsonb_build_array(round(r.roi,3),r.n)) FROM source_rows r WHERE r.telegram_id=u.telegram_id),'{}'::jsonb),
    coalesce((SELECT jsonb_object_agg(r.key,jsonb_build_array(round(r.roi,3),r.n)) FROM pair_rows r WHERE r.telegram_id=u.telegram_id),'{}'::jsonb)
  FROM users u;
$scores$;
REVOKE ALL ON FUNCTION public.sniper_live_attribution_performance() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_attribution_performance() TO service_role;

DO $patch$
DECLARE v_def text;
BEGIN
  SELECT pg_catalog.pg_get_functiondef('public.sniper_pre_launch_ready_targets(integer)'::pg_catalog.regprocedure) INTO v_def;
  IF (length(v_def)-length(replace(v_def,$old$      AND s.top_wallet_share <= 0.70$old$,'')))<>length($old$      AND s.top_wallet_share <= 0.70$old$) THEN
    RAISE EXCEPTION 'entry evidence anchor mismatch: public.sniper_pre_launch_ready_targets(integer)';
  END IF;
  v_def:=replace(v_def,$old$      AND s.top_wallet_share <= 0.70$old$,$new$      AND s.independent_buy_sol_5s >= 0.5
      AND s.independent_buy_sol_5s > s.sell_sol_5s
      AND s.top_wallet_share <= 0.55$new$);
  EXECUTE v_def;
  SELECT pg_catalog.pg_get_functiondef('public.sniper_live_pre_launch_order_prepare(bigint,uuid,text,numeric)'::pg_catalog.regprocedure) INTO v_def;
  IF (length(v_def)-length(replace(v_def,$old$  v_top_wallet_share numeric;$old$,'')))<>length($old$  v_top_wallet_share numeric;$old$) THEN
    RAISE EXCEPTION 'entry evidence anchor mismatch: public.sniper_live_pre_launch_order_prepare(bigint,uuid,text,numeric)';
  END IF;
  v_def:=replace(v_def,$old$  v_top_wallet_share numeric;$old$,$new$  v_top_wallet_share numeric;
  v_buy_sol_5s numeric;
  v_sell_sol_5s numeric;$new$);
  IF (length(v_def)-length(replace(v_def,$old$SELECT q.independent_buyers_5s,q.independent_buy_sol_3s,q.top_wallet_share
    INTO v_independent_buyers,v_independent_buy_sol,v_top_wallet_share$old$,'')))<>length($old$SELECT q.independent_buyers_5s,q.independent_buy_sol_3s,q.top_wallet_share
    INTO v_independent_buyers,v_independent_buy_sol,v_top_wallet_share$old$) THEN
    RAISE EXCEPTION 'entry evidence anchor mismatch: public.sniper_live_pre_launch_order_prepare(bigint,uuid,text,numeric)';
  END IF;
  v_def:=replace(v_def,$old$SELECT q.independent_buyers_5s,q.independent_buy_sol_3s,q.top_wallet_share
    INTO v_independent_buyers,v_independent_buy_sol,v_top_wallet_share$old$,$new$SELECT q.independent_buyers_5s,q.independent_buy_sol_3s,q.top_wallet_share,q.independent_buy_sol_5s,q.sell_sol_5s
    INTO v_independent_buyers,v_independent_buy_sol,v_top_wallet_share,v_buy_sol_5s,v_sell_sol_5s$new$);
  IF (length(v_def)-length(replace(v_def,$old$  IF coalesce(v_top_wallet_share,1)>0.70 THEN$old$,'')))<>length($old$  IF coalesce(v_top_wallet_share,1)>0.70 THEN$old$) THEN
    RAISE EXCEPTION 'entry evidence anchor mismatch: public.sniper_live_pre_launch_order_prepare(bigint,uuid,text,numeric)';
  END IF;
  v_def:=replace(v_def,$old$  IF coalesce(v_top_wallet_share,1)>0.70 THEN$old$,$new$  IF coalesce(v_buy_sol_5s,0)<0.5 THEN
    RAISE EXCEPTION 'pre_launch_insufficient_buy_volume_5s';
  END IF;
  IF coalesce(v_buy_sol_5s,0)<=coalesce(v_sell_sol_5s,0) THEN
    RAISE EXCEPTION 'pre_launch_net_sell_pressure';
  END IF;
  IF coalesce(v_top_wallet_share,1)>0.55 THEN$new$);
  IF (length(v_def)-length(replace(v_def,$old$    'topIndependentWalletShare5s', v_top_wallet_share,$old$,'')))<>length($old$    'topIndependentWalletShare5s', v_top_wallet_share,$old$) THEN
    RAISE EXCEPTION 'entry evidence anchor mismatch: public.sniper_live_pre_launch_order_prepare(bigint,uuid,text,numeric)';
  END IF;
  v_def:=replace(v_def,$old$    'topIndependentWalletShare5s', v_top_wallet_share,$old$,$new$    'topIndependentWalletShare5s', v_top_wallet_share,
    'independentBuyVolume5sSol', v_buy_sol_5s,
    'sellVolume5sSol', v_sell_sol_5s,$new$);
  EXECUTE v_def;
  SELECT pg_catalog.pg_get_functiondef('sniper.first_launch_buy_candidates()'::pg_catalog.regprocedure) INTO v_def;
  IF (length(v_def)-length(replace(v_def,$old$CROSS JOIN LATERAL sniper.live_entry_flow_quality(f.mint,l.creator,pg_catalog.clock_timestamp()) quality$old$,'')))<>length($old$CROSS JOIN LATERAL sniper.live_entry_flow_quality(f.mint,l.creator,pg_catalog.clock_timestamp()) quality$old$) THEN
    RAISE EXCEPTION 'entry evidence anchor mismatch: sniper.first_launch_buy_candidates()';
  END IF;
  v_def:=replace(v_def,$old$CROSS JOIN LATERAL sniper.live_entry_flow_quality(f.mint,l.creator,pg_catalog.clock_timestamp()) quality$old$,$new$CROSS JOIN LATERAL sniper.live_entry_flow_quality_v2(f.mint,l.creator,pg_catalog.clock_timestamp()) quality$new$);
  IF (length(v_def)-length(replace(v_def,$old$    AND quality.top_wallet_share <= 0.70$old$,'')))<>length($old$    AND quality.top_wallet_share <= 0.70$old$) THEN
    RAISE EXCEPTION 'entry evidence anchor mismatch: sniper.first_launch_buy_candidates()';
  END IF;
  v_def:=replace(v_def,$old$    AND quality.top_wallet_share <= 0.70$old$,$new$    AND quality.top_wallet_share <= 0.25
    AND quality.latest_trade_at >= pg_catalog.clock_timestamp()-interval '2 seconds'
    AND quality.latest_trade_side='buy'
    AND quality.latest_trade_trader IS NOT NULL AND quality.latest_trade_trader<>''
    AND quality.latest_trade_trader IS DISTINCT FROM l.creator$new$);
  IF (length(v_def)-length(replace(v_def,$old$    ) < s.max_open_positions$old$,'')))<>length($old$    ) < s.max_open_positions$old$) THEN
    RAISE EXCEPTION 'entry evidence anchor mismatch: sniper.first_launch_buy_candidates()';
  END IF;
  v_def:=replace(v_def,$old$    ) < s.max_open_positions$old$,$new$    ) < sniper.live_effective_open_limit(s.telegram_id,s.max_open_positions)$new$);
  EXECUTE v_def;
  SELECT pg_catalog.pg_get_functiondef('public.sniper_live_dex_entry_candidates()'::pg_catalog.regprocedure) INTO v_def;
  IF (length(v_def)-length(replace(v_def,$old$    AND f.last_at>=pg_catalog.now()-interval '10 seconds'$old$,'')))<>length($old$    AND f.last_at>=pg_catalog.now()-interval '10 seconds'$old$) THEN
    RAISE EXCEPTION 'entry evidence anchor mismatch: public.sniper_live_dex_entry_candidates()';
  END IF;
  v_def:=replace(v_def,$old$    AND f.last_at>=pg_catalog.now()-interval '10 seconds'$old$,$new$    AND f.last_at>=pg_catalog.now()-interval '5 seconds'$new$);
  EXECUTE v_def;
  SELECT pg_catalog.pg_get_functiondef('sniper.pre_launch_admissible_users()'::pg_catalog.regprocedure) INTO v_def;
  IF (length(v_def)-length(replace(v_def,$old$(u.max_open_positions -$old$,'')))<>length($old$(u.max_open_positions -$old$) THEN
    RAISE EXCEPTION 'entry evidence anchor mismatch: sniper.pre_launch_admissible_users()';
  END IF;
  v_def:=replace(v_def,$old$(u.max_open_positions -$old$,$new$(sniper.live_effective_open_limit(u.telegram_id,u.max_open_positions) -$new$);
  EXECUTE v_def;
  SELECT pg_catalog.pg_get_functiondef('public.sniper_live_entry_candidates_mux_v2()'::pg_catalog.regprocedure) INTO v_def;
  IF (length(v_def)-length(replace(v_def,$old$      ) < s.max_open_positions$old$,'')))<>length($old$      ) < s.max_open_positions$old$) THEN
    RAISE EXCEPTION 'entry evidence anchor mismatch: public.sniper_live_entry_candidates_mux_v2()';
  END IF;
  v_def:=replace(v_def,$old$      ) < s.max_open_positions$old$,$new$      ) < sniper.live_effective_open_limit(s.telegram_id,s.max_open_positions)$new$);
  EXECUTE v_def;
  SELECT pg_catalog.pg_get_functiondef('public.sniper_live_order_prepare(bigint,uuid,text,text,numeric,text)'::pg_catalog.regprocedure) INTO v_def;
  IF (length(v_def)-length(replace(v_def,$old$    IF coalesce(v_open_count,0)+coalesce(v_pending_buys,0)>=v_settings.max_open_positions THEN$old$,'')))<>length($old$    IF coalesce(v_open_count,0)+coalesce(v_pending_buys,0)>=v_settings.max_open_positions THEN$old$) THEN
    RAISE EXCEPTION 'entry evidence anchor mismatch: public.sniper_live_order_prepare(bigint,uuid,text,text,numeric,text)';
  END IF;
  v_def:=replace(v_def,$old$    IF coalesce(v_open_count,0)+coalesce(v_pending_buys,0)>=v_settings.max_open_positions THEN$old$,$new$    IF coalesce(v_open_count,0)+coalesce(v_pending_buys,0)>=sniper.live_effective_open_limit(p_telegram_id,v_settings.max_open_positions) THEN$new$);
  EXECUTE v_def;
END;
$patch$;

DO $smoke$
DECLARE q record;
BEGIN
  SELECT * INTO q FROM sniper.live_entry_flow_quality_v2(NULL,NULL,statement_timestamp());
  IF q.independent_buyers_5s IS DISTINCT FROM 0 OR q.latest_trade_at IS NOT NULL OR q.top_wallet_share IS DISTINCT FROM 1::numeric THEN
    RAISE EXCEPTION 'empty tape cannot create an entry';
  END IF;
  IF sniper.live_effective_open_limit(NULL,7) IS DISTINCT FROM 7 THEN
    RAISE EXCEPTION 'capacity guard must not invent loss history';
  END IF;
END;
$smoke$;
