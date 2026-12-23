-- Keep the accelerated First Launch lane event-scoped.
-- Ordinary Pump.fun candidates must continue through the established legacy strategy.
BEGIN;
SET LOCAL lock_timeout='3s';

DO $migration$
DECLARE
  v_definition text;
  v_old text;
  v_new text;
BEGIN
  -- The periodic/shared Pump candidate RPC is the standard strategy only.
  -- First Launch remains exclusively in sniper_first_launch_event_candidates().
  v_definition := pg_catalog.pg_get_functiondef(
    'public.sniper_live_entry_candidates()'::regprocedure
  );
  v_old := $old$BEGIN
 IF sniper.first_buy_only_active() THEN
   RETURN QUERY SELECT * FROM sniper.first_launch_buy_candidates();
 ELSE
   RETURN QUERY SELECT * FROM sniper.legacy_live_entry_candidates_before_first_buy();
 END IF;
END;$old$;
  v_new := $new$BEGIN
 -- Standard Pump lane is independent of the accelerated First Launch switch.
 RETURN QUERY SELECT * FROM sniper.legacy_live_entry_candidates_before_first_buy();
END;$new$;
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'sniper_live_entry_candidates wrapper shape changed; refusing unsafe rewrite';
  END IF;
  EXECUTE pg_catalog.replace(v_definition, v_old, v_new);

  -- Once Pump candidates are standard legacy candidates, restore the original
  -- MUX order: Boost/Listing, DEX/Jupiter, then ordinary Pump.
  v_definition := pg_catalog.pg_get_functiondef(
    'public.sniper_live_entry_candidates_mux_v2()'::regprocedure
  );
  v_old := 'row_number() OVER (ORDER BY CASE WHEN sniper.first_buy_only_active() THEN p.entry_at END ASC, p.entry_at DESC, p.mint) AS ordinality';
  v_new := 'row_number() OVER (ORDER BY p.entry_at DESC, p.mint) AS ordinality';
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'sniper_live_entry_candidates_mux_v2 Pump ordering changed; refusing unsafe rewrite';
  END IF;
  v_definition := pg_catalog.replace(v_definition, v_old, v_new);

  v_old := 'CASE WHEN sniper.first_buy_only_active() THEN 4 ELSE 1 END AS route_priority';
  v_new := '1 AS route_priority';
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'sniper_live_entry_candidates_mux_v2 Pump priority changed; refusing unsafe rewrite';
  END IF;
  EXECUTE pg_catalog.replace(v_definition, v_old, v_new);

  -- Order preparation recognizes a First Launch candidate only when it still
  -- qualifies under the accelerated 3-second/50% gate. Every other Pump BUY
  -- must pass the normal recent-BUY and sell-pressure checks, even while the
  -- First Launch feature is enabled. DEX keeps its existing standard path.
  v_definition := pg_catalog.pg_get_functiondef(
    'public.sniper_live_order_prepare(bigint,uuid,text,text,numeric,text)'::regprocedure
  );
  v_old := $old$IF sniper.first_buy_only_active() AND pg_catalog.current_setting('app.sniper_first_buy_dex_route',true) IS DISTINCT FROM 'on' THEN
 IF NOT EXISTS (SELECT 1 FROM sniper.first_launch_buy_candidates() c WHERE c.telegram_id=p_telegram_id AND c.mint=p_mint AND c.max_trade_sol=p_amount) THEN RAISE EXCEPTION 'first_launch_buy_signal_stale_or_unavailable'; END IF;
 ELSE v_market_now := pg_catalog.clock_timestamp();
    SELECT l.creator INTO v_creator FROM sniper.launches l WHERE l.mint=p_mint;
    IF NOT FOUND THEN RAISE EXCEPTION 'live_entry_signal_stale_or_reversed'; END IF;
    -- The last independent BUY is the entry reference. A later SELL must not
    -- erase a still-fresh BUY; sell pressure is evaluated separately below.
    SELECT
      (array_agg(t.side ORDER BY t.event_at DESC,t.id DESC)
        FILTER (WHERE t.side='buy'
          AND (v_creator IS NULL OR t.trader IS DISTINCT FROM v_creator)))[1],
      (array_agg(t.trader ORDER BY t.event_at DESC,t.id DESC)
        FILTER (WHERE t.side='buy'
          AND (v_creator IS NULL OR t.trader IS DISTINCT FROM v_creator)))[1],
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side='buy'
        AND (v_creator IS NULL OR t.trader IS DISTINCT FROM v_creator)),0),
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side='sell'),0)
    INTO v_latest_side,v_latest_trader,v_buy_sol,v_sell_sol
    FROM sniper.token_trades t
    WHERE t.mint=p_mint
      AND t.event_at BETWEEN v_market_now-interval '5 seconds' AND v_market_now
      AND t.received_at BETWEEN v_market_now-interval '5 seconds' AND v_market_now+interval '5 seconds'
      AND t.price_sol>0 AND t.sol_amount>0 AND t.token_amount>0;
    IF v_latest_side IS DISTINCT FROM 'buy' OR v_latest_trader IS NULL
       OR (v_creator IS NOT NULL AND v_latest_trader=v_creator) THEN
      RAISE EXCEPTION 'live_entry_signal_stale_or_reversed';
    END IF;
    IF v_sell_sol>=0.20 AND v_sell_sol>=1.5*greatest(v_buy_sol,0.001) THEN
      RAISE EXCEPTION 'live_entry_sell_pressure';
    END IF;
 END IF;$old$;
  v_new := $new$IF sniper.first_buy_only_active()
   AND pg_catalog.current_setting('app.sniper_first_buy_dex_route',true) IS DISTINCT FROM 'on'
   AND EXISTS (
     SELECT 1 FROM sniper.first_launch_buy_candidates() c
     WHERE c.telegram_id=p_telegram_id
       AND c.mint=p_mint
       AND c.max_trade_sol=p_amount
   ) THEN
   -- The dedicated First Launch RPC has just revalidated the accelerated signal.
   NULL;
 ELSE
   -- Standard Pump and DEX entries retain the normal latest-BUY/sell-pressure gate.
   v_market_now := pg_catalog.clock_timestamp();
    SELECT l.creator INTO v_creator FROM sniper.launches l WHERE l.mint=p_mint;
    IF NOT FOUND THEN RAISE EXCEPTION 'live_entry_signal_stale_or_reversed'; END IF;
    -- The last independent BUY is the entry reference. A later SELL must not
    -- erase a still-fresh BUY; sell pressure is evaluated separately below.
    SELECT
      (array_agg(t.side ORDER BY t.event_at DESC,t.id DESC)
        FILTER (WHERE t.side='buy'
          AND (v_creator IS NULL OR t.trader IS DISTINCT FROM v_creator)))[1],
      (array_agg(t.trader ORDER BY t.event_at DESC,t.id DESC)
        FILTER (WHERE t.side='buy'
          AND (v_creator IS NULL OR t.trader IS DISTINCT FROM v_creator)))[1],
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side='buy'
        AND (v_creator IS NULL OR t.trader IS DISTINCT FROM v_creator)),0),
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side='sell'),0)
    INTO v_latest_side,v_latest_trader,v_buy_sol,v_sell_sol
    FROM sniper.token_trades t
    WHERE t.mint=p_mint
      AND t.event_at BETWEEN v_market_now-interval '5 seconds' AND v_market_now
      AND t.received_at BETWEEN v_market_now-interval '5 seconds' AND v_market_now+interval '5 seconds'
      AND t.price_sol>0 AND t.sol_amount>0 AND t.token_amount>0;
    IF v_latest_side IS DISTINCT FROM 'buy' OR v_latest_trader IS NULL
       OR (v_creator IS NOT NULL AND v_latest_trader=v_creator) THEN
      RAISE EXCEPTION 'live_entry_signal_stale_or_reversed';
    END IF;
    IF v_sell_sol>=0.20 AND v_sell_sol>=1.5*greatest(v_buy_sol,0.001) THEN
      RAISE EXCEPTION 'live_entry_sell_pressure';
    END IF;
 END IF;$new$;
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'sniper_live_order_prepare market gate changed; refusing unsafe rewrite';
  END IF;
  EXECUTE pg_catalog.replace(v_definition, v_old, v_new);
END;
$migration$;

COMMIT;
