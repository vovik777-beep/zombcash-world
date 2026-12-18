-- Manual read-only shadow scan for high-cap first-buy launches.
-- The $2k-$10k band is an analysis cohort, NOT a live eligibility rule.
-- No delay, order, position or risk setting is created by this query.
-- "First" means the first observed independent BUY in our retained data,
-- not a claim of complete chain coverage. USD caps use the latest SOL/USD tick.
WITH launches AS MATERIALIZED (
  SELECT mint,token_symbol,creator,event_at
  FROM sniper.launches
  WHERE event_at>=pg_catalog.now()-interval '30 minutes'
), fx AS (
  SELECT price_usd FROM sniper.sol_usd_price WHERE singleton_id=1
    AND price_usd>0 AND updated_at>=pg_catalog.now()-interval '60 seconds'
), first_buys AS (
  SELECT l.mint,l.token_symbol,l.event_at AS launch_at,
         f.event_at AS first_buy_at,f.received_at AS first_received_at,
         f.price_sol,f.sol_amount,
         f.market_cap_sol*fx.price_usd AS first_cap_usd
    FROM launches l CROSS JOIN fx
    CROSS JOIN LATERAL (
      SELECT t.event_at,t.received_at,t.price_sol,t.sol_amount,t.market_cap_sol
      FROM sniper.token_trades t
      WHERE t.mint=l.mint AND t.side='buy' AND t.trader IS NOT NULL
        AND t.trader IS DISTINCT FROM l.creator
        AND t.sol_amount>0 AND t.token_amount>0 AND t.price_sol>0
        AND t.event_at>=l.event_at
      ORDER BY t.event_at,t.id LIMIT 1
    ) f
    WHERE f.market_cap_sol>0
), cohort AS (
  SELECT *,
         extract(epoch FROM first_received_at-first_buy_at) AS feed_lag_seconds,
         extract(epoch FROM first_buy_at-launch_at) AS launch_to_buy_seconds
  FROM first_buys
  WHERE first_cap_usd>2000 AND first_cap_usd<=10000
)
SELECT mint,token_symbol,first_buy_at,first_received_at,
       round(first_cap_usd,2) AS first_cap_usd,
       round(sol_amount,5) AS first_buy_sol,
       round(feed_lag_seconds,2) AS feed_lag_seconds,
       round(launch_to_buy_seconds,2) AS launch_to_buy_seconds,
       feed_lag_seconds BETWEEN 0 AND 5 AS timely_first_buy,
       first_buy_at>=pg_catalog.now()-interval '25 seconds'
         AND first_received_at<=pg_catalog.now() AS within_first_buy_window
FROM cohort ORDER BY first_buy_at DESC LIMIT 500;
