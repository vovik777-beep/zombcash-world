-- Manual bounded 30-minute replay; caps use current FX as an approximation.
-- Price marks, not executable fills, fees or slippage; future peak is retrospective only.
-- Thresholds are illustrative, not validated live settings.
WITH launches AS MATERIALIZED (
 SELECT l.mint,l.creator,l.event_at
 FROM sniper.launches l WHERE l.pool='pump' AND l.event_at BETWEEN now()-interval '30 minutes' AND now()-interval '90 seconds'
 ORDER BY l.event_at DESC LIMIT 180
), first_observed AS MATERIALIZED (
 SELECT l.*,b.event_at AS first_event,b.received_at AS first_received,b.price_sol AS first_price,
        coalesce(nullif(b.market_cap_sol,0),b.price_sol*1000000000)*fx.price_usd first_cap
 FROM launches l CROSS JOIN sniper.sol_usd_price fx
 CROSS JOIN LATERAL (
  SELECT t.event_at,t.received_at,t.price_sol,t.market_cap_sol FROM sniper.token_trades t
  WHERE t.mint=l.mint AND t.side='buy' AND t.trader IS NOT NULL AND t.trader IS DISTINCT FROM l.creator
   AND t.price_sol>0 AND t.sol_amount>0 AND t.event_at BETWEEN l.event_at-interval '2 seconds' AND l.event_at+interval '60 seconds'
  ORDER BY t.received_at,t.id LIMIT 1
 ) b
 WHERE fx.singleton_id=1 AND fx.price_usd>0 AND b.received_at-b.event_at BETWEEN interval '-2 seconds' AND interval '5 seconds'
 AND b.received_at<now()-interval '30 seconds'
), sample AS MATERIALIZED (
 SELECT f.*,s.*,p.* FROM first_observed f
 CROSS JOIN LATERAL (
  SELECT count(distinct t.trader) FILTER (WHERE t.side='buy' AND t.trader IS DISTINCT FROM f.creator) AS buyers,
   count(*) FILTER (WHERE t.side='buy' AND t.trader IS DISTINCT FROM f.creator) AS buys,
   count(*) FILTER (WHERE t.side='sell') AS sells,
   coalesce(sum(t.sol_amount) FILTER (WHERE t.side='buy' AND t.trader IS DISTINCT FROM f.creator),0) AS buy_sol,
   coalesce(sum(t.sol_amount) FILTER (WHERE t.side='sell'),0) AS sell_sol,
   count(*) FILTER (WHERE t.side='buy' AND t.received_at<f.first_received+interval '2 seconds' AND t.trader IS DISTINCT FROM f.creator) AS first2,
   count(*) FILTER (WHERE t.side='buy' AND t.received_at>=f.first_received+interval '2 seconds' AND t.trader IS DISTINCT FROM f.creator) AS next3,
   count(distinct round(t.sol_amount,3)) FILTER (WHERE t.side='buy') AS distinct_buy_sizes,
   (array_agg(t.price_sol ORDER BY t.received_at DESC,t.id DESC))[1] AS decision_price,
   (array_agg(t.side ORDER BY t.received_at DESC,t.id DESC))[1] as decision_side
  FROM sniper.token_trades t WHERE t.mint=f.mint AND t.price_sol>0 AND t.sol_amount>0 AND t.trader IS NOT NULL
   AND t.event_at BETWEEN f.first_event-interval '2 seconds' AND f.first_event+interval '25 seconds'
   AND t.received_at BETWEEN f.first_received AND f.first_received+interval '5 seconds'
   AND t.event_at<=f.first_received+interval '5 seconds' AND t.received_at-t.event_at<=interval '5 seconds'
 ) s
 CROSS JOIN LATERAL (
  SELECT max(t.price_sol) AS peak, (array_agg(t.price_sol ORDER BY t.received_at DESC,t.id DESC))[1] AS exit_price
  FROM sniper.token_trades t WHERE t.mint=f.mint AND t.price_sol>0
   AND t.event_at BETWEEN f.first_event-interval '2 seconds' AND f.first_event+interval '40 seconds'
   AND t.received_at>f.first_received+interval '5 seconds' AND t.received_at<=f.first_received+interval '25 seconds'
   AND t.event_at<=f.first_received+interval '25 seconds' AND t.received_at-t.event_at<=interval '5 seconds'
 ) p
 WHERE f.first_cap>2000 AND f.first_cap<=10000 AND s.decision_price>0 AND p.exit_price>0
), labels AS (
 SELECT *, (peak/decision_price-1)*100 AS peak_pct, (exit_price/decision_price-1)*100 AS exit_pct FROM sample
), cohorts AS (
 SELECT 'all' AS cohort,* FROM labels
 UNION ALL SELECT 'buyers>=4',* FROM labels WHERE buyers>=4
 UNION ALL SELECT 'net_inflow>=0.5_SOL_buy_sell>=2',* FROM labels WHERE buy_sol-sell_sol>=0.5 AND buy_sol>=2*sell_sol
 UNION ALL SELECT 'accelerating_buy_count',* FROM labels WHERE next3>=3 AND next3*2>first2*3
 UNION ALL SELECT 'repeat_sizes_or_wallets',* FROM labels WHERE buys>=5 AND (distinct_buy_sizes*2<=buys OR buyers*2<=buys)
 UNION ALL SELECT 'combined_inflow_breadth_accel',* FROM labels WHERE buyers>=4 AND buy_sol-sell_sol>=0.5 AND buy_sol>=2*sell_sol AND next3>=3 AND next3*2>first2*3
)
SELECT cohort,count(*) n,count(*) FILTER (WHERE peak_pct>=20) AS peak20,count(*) FILTER (WHERE exit_pct>0) AS positive_exit,round(avg(exit_pct),2) AS avg_exit_pct,round((percentile_cont(0.5) within group(order by exit_pct))::numeric,2) AS median_exit_pct FROM cohorts GROUP BY cohort ORDER BY n DESC;
