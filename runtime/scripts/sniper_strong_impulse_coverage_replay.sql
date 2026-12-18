-- Manual bounded read-only coverage replay. First qualifying observed signal, price mark one second later,
-- 15-20 second exit mark; missing price observations are retained. No executable fill, slippage or fee guarantee.
-- Caps use current FX, and attempt matching is by mint, not a recorded signal label.
WITH l AS MATERIALIZED (
 SELECT mint,creator,event_at,received_at,pool FROM sniper.launches
 WHERE pool='pump' AND event_at BETWEEN now()-interval '20 minutes' AND now()-interval '90 seconds'
 ORDER BY event_at DESC LIMIT 600
), f AS MATERIALIZED (
 SELECT l.*,b.event_at first_at,b.received_at first_received,b.price_sol first_price,
        coalesce(nullif(b.market_cap_sol,0),b.price_sol*1000000000)*fx.price_usd first_cap,fx.price_usd
 FROM l CROSS JOIN sniper.sol_usd_price fx
 CROSS JOIN LATERAL (
  SELECT event_at,received_at,price_sol,market_cap_sol FROM sniper.token_trades
  WHERE mint=l.mint AND side='buy' AND trader IS NOT NULL AND trader IS DISTINCT FROM l.creator AND sol_amount>0 AND price_sol>0 AND token_amount>0
  ORDER BY event_at,id LIMIT 1
 ) b
 WHERE fx.singleton_id=1 AND fx.price_usd>0 AND b.received_at<=now()-interval '70 seconds'
  AND b.received_at-b.event_at BETWEEN interval '-2 seconds' AND interval '5 seconds'
  AND coalesce(nullif(b.market_cap_sol,0),b.price_sol*1000000000)*fx.price_usd>2000
  AND coalesce(nullif(b.market_cap_sol,0),b.price_sol*1000000000)*fx.price_usd<=10000
), triggers AS MATERIALIZED (
 SELECT f.mint,f.event_at,f.first_at,f.first_cap,s.*,
 EXISTS(SELECT 1 FROM sniper.live_orders o WHERE o.mint=f.mint AND o.side='buy' AND o.created_at>=f.event_at AND o.created_at<=f.first_at+interval '30 seconds') attempted
 FROM f CROSS JOIN LATERAL (
  SELECT t0.received_at signal_at,stats.buyers,stats.buy_sol,stats.sell_sol,stats.last_price,stats.last_side,
    coalesce(nullif(stats.last_cap_sol,0),stats.last_price*1000000000)*f.price_usd signal_cap
  FROM sniper.token_trades t0
  CROSS JOIN LATERAL (
   SELECT count(DISTINCT t.trader) FILTER(WHERE t.side='buy' AND t.trader IS DISTINCT FROM f.creator AND t.sol_amount>=0.001) buyers,
      coalesce(sum(t.sol_amount) FILTER(WHERE t.side='buy' AND t.trader IS DISTINCT FROM f.creator),0) buy_sol,
      coalesce(sum(t.sol_amount) FILTER(WHERE t.side='sell'),0) sell_sol,
      count(*) FILTER(WHERE t.side='buy' AND t.trader IS DISTINCT FROM f.creator) buys,
      count(DISTINCT round(t.sol_amount,3)) FILTER(WHERE t.side='buy' AND t.trader IS DISTINCT FROM f.creator) sizes,
      max(t.wallet_buy_sol) top_wallet_sol,max(t.event_at) latest_at,
      (array_agg(t.price_sol ORDER BY t.event_at DESC,t.id DESC))[1] last_price,
      (array_agg(t.market_cap_sol ORDER BY t.event_at DESC,t.id DESC))[1] last_cap_sol,
      (array_agg(t.side ORDER BY t.event_at DESC,t.id DESC))[1] last_side,
      (array_agg(t.trader ORDER BY t.event_at DESC,t.id DESC))[1] last_trader
   FROM (SELECT t.*,sum(t.sol_amount) FILTER (WHERE t.side='buy' AND t.trader IS DISTINCT FROM f.creator) OVER (PARTITION BY t.trader) wallet_buy_sol
   FROM sniper.token_trades t
   WHERE t.mint=f.mint AND t.event_at BETWEEN greatest(f.first_at,t0.received_at-interval '5 seconds') AND t0.received_at
     AND t.received_at BETWEEN t0.received_at-interval '5 seconds' AND t0.received_at
     AND t.received_at-t.event_at BETWEEN interval '-2 seconds' AND interval '5 seconds'
     AND t.sol_amount>0 AND t.token_amount>0 AND t.price_sol>0 AND t.trader IS NOT NULL) t
  ) stats
  WHERE t0.mint=f.mint AND t0.side='buy' AND t0.trader IS NOT NULL AND t0.trader IS DISTINCT FROM f.creator
    AND t0.event_at BETWEEN f.first_at AND f.first_at+interval '25 seconds'
    AND t0.received_at BETWEEN f.first_received AND f.first_at+interval '25 seconds'
    AND t0.received_at-t0.event_at BETWEEN interval '0 seconds' AND interval '5 seconds'
    AND stats.buyers>=8 AND stats.buy_sol>=3 AND stats.buy_sol>=2*stats.sell_sol
    AND stats.top_wallet_sol<=0.65*stats.buy_sol AND stats.sizes*2>stats.buys AND stats.buyers*2>=stats.buys
    AND stats.latest_at>=t0.received_at-interval '2 seconds'
    AND stats.last_side='buy' AND stats.last_trader IS DISTINCT FROM f.creator
    AND coalesce(nullif(stats.last_cap_sol,0),stats.last_price*1000000000)*f.price_usd>2000
    AND coalesce(nullif(stats.last_cap_sol,0),stats.last_price*1000000000)*f.price_usd<=10000
  ORDER BY t0.received_at,t0.id LIMIT 1
 ) s
), results AS (
 SELECT t.*,e.entry_price,e.entry_received, x.exit_price,x.exit_received,x.peak_price,
   round(extract(epoch FROM t.signal_at-t.first_at)::numeric,2) age_s,
   round(100*(x.exit_price/nullif(e.entry_price,0)-1),2) gross_pct,
   round(100*(x.peak_price/nullif(e.entry_price,0)-1),2) peak_pct
 FROM triggers t
 LEFT JOIN LATERAL (
   SELECT price_sol entry_price,received_at entry_received FROM sniper.token_trades
   WHERE mint=t.mint AND price_sol>0 AND event_at BETWEEN t.signal_at-interval '2 seconds' AND t.signal_at+interval '4 seconds'
    AND received_at BETWEEN t.signal_at+interval '1 second' AND t.signal_at+interval '4 seconds'
    AND event_at<=received_at AND received_at-event_at<=interval '5 seconds' ORDER BY received_at,id LIMIT 1
 ) e ON true
 LEFT JOIN LATERAL (
   SELECT (array_agg(price_sol ORDER BY received_at DESC,id DESC) FILTER (WHERE received_at>=e.entry_received+interval '15 seconds'))[1] exit_price,
          max(received_at) FILTER (WHERE received_at>=e.entry_received+interval '15 seconds') exit_received,max(price_sol) peak_price
   FROM sniper.token_trades WHERE mint=t.mint AND price_sol>0
    AND event_at BETWEEN e.entry_received-interval '2 seconds' AND e.entry_received+interval '20 seconds'
    AND received_at BETWEEN e.entry_received AND e.entry_received+interval '20 seconds'
    AND event_at<=received_at AND received_at-event_at<=interval '5 seconds'
 ) x ON true
)
SELECT (SELECT count(*) FROM l) scanned,(SELECT count(*) FROM f) timely_highcap,(SELECT count(*) FROM triggers) qualifying,
  (SELECT count(*) FROM triggers WHERE NOT attempted) skipped,
  coalesce((SELECT jsonb_agg(to_jsonb(r)-'mint'-'event_at'-'first_at'-'entry_received'-'exit_received') FROM results r),'[]') AS outcomes;
