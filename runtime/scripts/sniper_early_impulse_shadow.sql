-- Read-only, on-demand discovery: early impulse + suspected mechanical volume.
-- Never submits orders or changes live filters; no extra waiting in the trading loop.
-- First BUY is the earliest recorded independent purchase, not token creation time.
-- Indicators are unvalidated research signals; repeated sizes alone are not evidence of wash trading.
WITH fresh_mints AS MATERIALIZED (
  SELECT DISTINCT t.mint
  FROM sniper.token_trades t
  WHERE t.received_at BETWEEN now()-interval '25 seconds' AND now()
    AND t.event_at BETWEEN now()-interval '25 seconds' AND now()
    AND t.received_at-t.event_at BETWEEN interval '-2 seconds' AND interval '5 seconds'
), first_buys AS MATERIALIZED (
  SELECT l.mint,l.token_symbol,l.creator,b.event_at AS first_buy_at,
    b.received_at AS first_received_at,b.price_sol AS first_price,b.v_sol_in_bonding_curve AS first_curve_sol,
    coalesce(nullif(b.market_cap_sol,0),b.price_sol*1000000000)*fx.price_usd AS first_cap_usd,
    fx.price_usd
  FROM fresh_mints fm JOIN sniper.launches l ON l.mint=fm.mint AND l.pool='pump'
  CROSS JOIN sniper.sol_usd_price fx
  CROSS JOIN LATERAL (
    SELECT t.event_at,t.received_at,t.price_sol,t.market_cap_sol,t.v_sol_in_bonding_curve
    FROM sniper.token_trades t
    WHERE t.mint=l.mint AND t.side='buy' AND t.trader IS NOT NULL
      AND t.trader IS DISTINCT FROM l.creator AND t.price_sol>0 AND t.sol_amount>0 AND t.token_amount>0
    ORDER BY t.event_at,t.id LIMIT 1
  ) b
  WHERE fx.singleton_id=1 AND fx.price_usd>0 AND fx.updated_at>=now()-interval '60 seconds'
    AND b.event_at BETWEEN now()-interval '25 seconds' AND now()
    AND b.received_at<=now()
    AND b.received_at-b.event_at BETWEEN interval '-2 seconds' AND interval '5 seconds'
    AND coalesce(nullif(b.market_cap_sol,0),b.price_sol*1000000000)*fx.price_usd>2000
    AND coalesce(nullif(b.market_cap_sol,0),b.price_sol*1000000000)*fx.price_usd<=10000
), recent AS MATERIALIZED (
  SELECT f.mint,t.trader,t.side,t.sol_amount,t.price_sol,t.market_cap_sol,t.v_sol_in_bonding_curve,t.received_at,t.event_at,t.id
  FROM first_buys f JOIN sniper.token_trades t ON t.mint=f.mint
  WHERE t.event_at BETWEEN greatest(f.first_buy_at,now()-interval '5 seconds') AND now()
    AND t.received_at BETWEEN now()-interval '5 seconds' AND now()
    AND t.received_at-t.event_at BETWEEN interval '-2 seconds' AND interval '5 seconds'
    AND t.sol_amount>0 AND t.price_sol>0 AND t.token_amount>0 AND t.trader IS NOT NULL
    AND (t.side='sell' OR t.trader IS DISTINCT FROM f.creator)
), wallet_stats AS (
  SELECT mint,trader,
    count(*) FILTER (WHERE side='buy') AS buys,
    count(*) FILTER (WHERE side='sell') AS sells,
    coalesce(sum(sol_amount) FILTER (WHERE side='buy'),0) AS buy_sol
  FROM recent GROUP BY mint,trader
), concentration AS (
  SELECT mint,max(buy_sol) AS top_buyer_sol,
    count(*) FILTER(WHERE buys>0 AND sells>0) AS two_way_wallets,
    count(*) FILTER(WHERE buys>=3) AS repeat_buy_wallets
  FROM wallet_stats GROUP BY mint
), flow AS (
  SELECT mint,
    count(*) FILTER(WHERE side='buy') AS buys,
    count(DISTINCT trader) FILTER(WHERE side='buy') AS unique_buyers,
    coalesce(sum(sol_amount) FILTER(WHERE side='buy'),0) AS buy_sol,
    coalesce(sum(sol_amount) FILTER(WHERE side='sell'),0) AS sell_sol,
    count(*) FILTER(WHERE side='buy' AND received_at<now()-interval '3 seconds') AS older_2s_buys,
    count(*) FILTER(WHERE side='buy' AND received_at>=now()-interval '3 seconds') AS latest_3s_buys,
    count(DISTINCT round(sol_amount,3)) FILTER(WHERE side='buy') AS distinct_buy_sizes,
    (array_agg(side ORDER BY event_at DESC,id DESC))[1] AS latest_side,
    (array_agg(price_sol ORDER BY event_at DESC,id DESC))[1] AS latest_price,
    (array_agg(market_cap_sol ORDER BY event_at DESC,id DESC))[1] AS latest_cap_sol,
    (array_agg(v_sol_in_bonding_curve ORDER BY event_at DESC,id DESC))[1] AS latest_curve_sol
  FROM recent GROUP BY mint
)
SELECT f.mint,f.token_symbol,round(extract(epoch FROM now()-f.first_buy_at)::numeric,2) AS age_seconds,
  round(f.first_cap_usd,2) AS first_cap_usd,
  round(coalesce(nullif(a.latest_cap_sol,0),a.latest_price*1000000000)*f.price_usd,2) AS current_cap_usd,
  a.buys,a.unique_buyers,round(a.buy_sol-a.sell_sol,5) AS net_sol_5s,
  round(a.buy_sol/nullif(a.sell_sol,0),2) AS buy_sell_ratio,
  a.older_2s_buys,a.latest_3s_buys,
  (now()-f.first_buy_at>=interval '5 seconds' AND a.latest_3s_buys*2>a.older_2s_buys*3 AND a.latest_3s_buys>=3) AS acceleration_hint,
  round(a.latest_curve_sol-f.first_curve_sol,5) AS curve_sol_delta,
  round(c.top_buyer_sol/nullif(a.buy_sol,0),3) AS top_wallet_share,
  c.two_way_wallets,c.repeat_buy_wallets,
  (a.buys>=5 AND (a.distinct_buy_sizes*2<=a.buys OR a.unique_buyers*2<=a.buys OR c.two_way_wallets>0)) AS mechanical_volume_hint,
  a.latest_side
FROM first_buys f JOIN flow a USING(mint) JOIN concentration c USING(mint)
WHERE a.buys>0
ORDER BY a.buy_sol-a.sell_sol DESC,a.unique_buyers DESC,f.first_buy_at DESC
LIMIT 100;
