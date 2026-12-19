-- Preserve fresh independent BUY as the entry reference even when a SELL is the
-- most recent tick. Sell pressure remains an independent last-mile guard.
DO $$
DECLARE
  v_def text;
  v_old text;
  v_new text;
BEGIN
  SELECT pg_get_functiondef(
    'public.sniper_live_order_prepare(bigint,uuid,text,text,numeric,text)'::regprocedure
  ) INTO v_def;

  v_old := $old$
    SELECT
      (array_agg(t.side ORDER BY t.event_at DESC,t.id DESC))[1],
      (array_agg(t.trader ORDER BY t.event_at DESC,t.id DESC))[1],
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side='buy'
        AND (v_creator IS NULL OR t.trader IS DISTINCT FROM v_creator)),0),
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side='sell'),0)
    INTO v_latest_side,v_latest_trader,v_buy_sol,v_sell_sol
    FROM sniper.token_trades t
    WHERE t.mint=p_mint
      AND t.event_at BETWEEN v_market_now-interval '5 seconds' AND v_market_now
      AND t.received_at BETWEEN v_market_now-interval '5 seconds' AND v_market_now+interval '5 seconds'
      AND t.price_sol>0 AND t.sol_amount>0 AND t.token_amount>0;
$old$;

  v_new := $new$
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
$new$;

  -- The target definition may already be present if the function was updated
  -- out-of-band before this migration was recorded. Treat that state as done.
  IF position(v_new in v_def)>0 THEN
    RETURN;
  END IF;

  IF position(v_old in v_def)=0 THEN
    RAISE EXCEPTION 'expected live-order market gate not found; migration stopped';
  END IF;

  EXECUTE replace(v_def, v_old, v_new);
END $$;
