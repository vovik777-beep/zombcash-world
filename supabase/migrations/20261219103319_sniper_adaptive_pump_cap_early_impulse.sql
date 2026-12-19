CREATE OR REPLACE FUNCTION public.sniper_live_entry_candidates()
 RETURNS TABLE(telegram_id bigint, mint text, launch_at timestamp with time zone, entry_at timestamp with time zone, entry_price_sol numeric, entry_trader text, max_trade_sol numeric, max_slippage_bps integer)
 LANGUAGE sql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
WITH fresh_mints AS MATERIALIZED (
  SELECT DISTINCT t.mint FROM sniper.token_trades t
  WHERE t.received_at >= pg_catalog.now()-interval '25 seconds'
    AND t.received_at <= pg_catalog.now()+interval '5 seconds'
    AND t.event_at >= pg_catalog.now()-interval '25 seconds'
    AND t.event_at <= pg_catalog.now()+interval '5 seconds'
    AND t.received_at-t.event_at <= interval '25 seconds'
),
eligible AS (
  SELECT
    s.telegram_id, s.max_trade_sol, s.max_slippage_bps,
    s.min_buy_count, s.buy_window_seconds,
    s.exclude_mayhem, s.require_socials, s.creator_policy,
    l.mint, l.creator, l.event_at AS launch_at
  FROM sniper.user_settings s
  JOIN sniper.wallets w
    ON w.telegram_id=s.telegram_id
   AND w.status='active'
   AND w.custody_mode='managed'
   AND w.vault_secret_id IS NOT NULL
  JOIN fresh_mints fm ON TRUE
  JOIN sniper.launches l ON l.mint=fm.mint
  WHERE s.mode='live'
    AND s.enabled IS TRUE
    AND s.live_armed IS TRUE
    AND s.live_confirmed_at IS NOT NULL
    AND (NOT s.exclude_mayhem OR l.is_mayhem IS NOT TRUE)
    AND (NOT s.require_socials OR EXISTS (
      SELECT 1 FROM sniper.token_social_status ss
      WHERE ss.mint=l.mint AND ss.has_socials IS TRUE
    ))
    AND NOT EXISTS (
      SELECT 1 FROM sniper.positions p
      WHERE p.telegram_id=s.telegram_id AND p.mint=l.mint
    )
    AND NOT EXISTS (
      SELECT 1 FROM sniper.live_orders o
      WHERE o.telegram_id=s.telegram_id AND o.mint=l.mint AND o.side='buy'
    )
    AND (
      (SELECT count(*) FROM sniper.positions p
       WHERE p.telegram_id=s.telegram_id
         AND p.status IN ('buy_pending','open','sell_pending'))
      +
      (SELECT count(*) FROM sniper.live_orders o
       WHERE o.telegram_id=s.telegram_id AND o.side='buy'
         AND (o.status IN ('prepared','broadcasting','submitted','unknown')
           OR (o.status='confirmed' AND NOT EXISTS (
             SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id
           )))
      )
    ) < s.max_open_positions
    AND NOT (s.creator_policy='first' AND l.creator IS NOT NULL
      AND (SELECT count(*) FROM sniper.launches h WHERE h.creator=l.creator)>1)
    AND NOT (s.creator_policy='repeat' AND (l.creator IS NULL
      OR (SELECT count(*) FROM sniper.launches h WHERE h.creator=l.creator)<=1))
),
first_buy_base AS (
  SELECT e.*, fb.event_at AS first_buy_at, fb.received_at AS first_buy_received_at,
         fb.price_sol AS first_buy_price, fb.trader AS first_buy_trader,
         fb.market_cap_sol AS first_buy_market_cap_sol
  FROM eligible e
  CROSS JOIN LATERAL (
    SELECT t.event_at,t.received_at,t.price_sol,t.trader,t.market_cap_sol
    FROM sniper.token_trades t
    WHERE t.mint=e.mint AND t.side='buy'
      AND t.price_sol>0 AND t.sol_amount>0 AND t.token_amount>0
      AND t.trader IS NOT NULL
      AND (e.creator IS NULL OR t.trader IS DISTINCT FROM e.creator)
    ORDER BY t.event_at,t.id
    LIMIT 1
  ) fb
  WHERE fb.event_at BETWEEN pg_catalog.now()-interval '25 seconds'
                        AND pg_catalog.now()
    AND fb.received_at>=pg_catalog.now()-interval '25 seconds'
    AND fb.received_at<=pg_catalog.now()+interval '5 seconds'
    AND fb.received_at-fb.event_at<=interval '25 seconds'
),
early_base AS (
  SELECT b.* FROM first_buy_base b
  WHERE TRUE
),
early_signal AS (
  SELECT
    e.telegram_id,e.mint,e.launch_at,
    sig.entry_at,sig.entry_price,sig.entry_trader,
    e.max_trade_sol,e.max_slippage_bps,e.first_buy_at
  FROM early_base e
  CROSS JOIN LATERAL (
    SELECT
      (array_agg(t.event_at ORDER BY t.event_at DESC,t.id DESC))[1] AS entry_at,
      (array_agg(t.price_sol ORDER BY t.event_at DESC,t.id DESC))[1] AS entry_price,
      (array_agg(t.trader ORDER BY t.event_at DESC,t.id DESC))[1] AS entry_trader,
      count(DISTINCT t.trader) FILTER (WHERE t.side='buy' AND t.trader IS NOT NULL
        AND t.price_sol>0 AND t.sol_amount>=0.001
        AND (e.creator IS NULL OR t.trader IS DISTINCT FROM e.creator)) AS buyers,
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side='buy'
        AND (e.creator IS NULL OR t.trader IS DISTINCT FROM e.creator)),0) AS buy_sol,
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side='sell'),0) AS sell_sol,
      max(t.event_at) AS latest_event,
      (array_agg(t.side ORDER BY t.event_at DESC,t.id DESC))[1] AS latest_side,
      coalesce(max(per_buyer.buy_sol) FILTER (WHERE e.creator IS NULL OR t.trader IS DISTINCT FROM e.creator),0) AS top_buyer_sol
    FROM sniper.token_trades t
    LEFT JOIN LATERAL (
      SELECT sum(x.sol_amount) AS buy_sol
      FROM sniper.token_trades x
      WHERE x.mint=e.mint AND x.side='buy' AND x.trader=t.trader
        AND x.event_at>=e.first_buy_at
        AND x.event_at<=e.first_buy_at+pg_catalog.make_interval(secs=>greatest(5,coalesce(e.buy_window_seconds,15)))
        AND x.received_at>=pg_catalog.now()-interval '25 seconds'
        AND x.received_at<=pg_catalog.now()+interval '5 seconds'
    ) per_buyer ON t.side='buy' AND t.trader IS NOT NULL
    WHERE t.mint=e.mint
      AND t.event_at>=e.first_buy_at
      AND t.event_at<=e.first_buy_at+pg_catalog.make_interval(secs=>greatest(5,coalesce(e.buy_window_seconds,15)))
      AND t.event_at<=pg_catalog.now()+interval '5 seconds'
      AND t.received_at>=pg_catalog.now()-interval '25 seconds'
      AND t.received_at<=pg_catalog.now()+interval '5 seconds'
      AND t.received_at-t.event_at<=interval '25 seconds'
      AND (t.side='sell' OR e.creator IS NULL OR t.trader IS DISTINCT FROM e.creator)
  ) sig
  WHERE sig.buyers>=greatest(1,coalesce(e.min_buy_count,1))
    AND sig.buy_sol>=greatest(0.01::numeric,2*sig.sell_sol)
    AND (sig.buyers=1 OR sig.top_buyer_sol<=0.60*sig.buy_sol)
    AND sig.latest_side='buy'
    AND sig.entry_price>0
),
momentum_base AS (
  SELECT e.*,
    stats.buyers,stats.buy_sol,stats.sell_sol,stats.top_buyer_sol,
    stats.latest_side,stats.entry_at,stats.entry_price,stats.entry_trader,
    stats.baseline_price
  FROM first_buy_base e
  CROSS JOIN LATERAL (
    SELECT
      count(DISTINCT t.trader) FILTER (WHERE t.side='buy' AND t.trader IS NOT NULL
        AND t.price_sol>0 AND t.sol_amount>=0.001
        AND (e.creator IS NULL OR t.trader IS DISTINCT FROM e.creator)) AS buyers,
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side='buy'
        AND (e.creator IS NULL OR t.trader IS DISTINCT FROM e.creator)),0) AS buy_sol,
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side='sell'),0) AS sell_sol,
      coalesce(max(concentration.buy_sol) FILTER (WHERE e.creator IS NULL OR t.trader IS DISTINCT FROM e.creator),0) AS top_buyer_sol,
      (array_agg(t.side ORDER BY t.event_at DESC,t.id DESC))[1] AS latest_side,
      (array_agg(t.event_at ORDER BY t.event_at DESC,t.id DESC))[1] AS entry_at,
      (array_agg(t.price_sol ORDER BY t.event_at DESC,t.id DESC))[1] AS entry_price,
      (array_agg(t.trader ORDER BY t.event_at DESC,t.id DESC))[1] AS entry_trader,
      (array_agg(t.price_sol ORDER BY t.event_at,t.id)
        FILTER (WHERE t.side='buy' AND t.price_sol>0
          AND (e.creator IS NULL OR t.trader IS DISTINCT FROM e.creator)))[1] AS baseline_price
    FROM sniper.token_trades t
    LEFT JOIN LATERAL (
      SELECT sum(x.sol_amount) AS buy_sol
      FROM sniper.token_trades x
      WHERE x.mint=e.mint AND x.side='buy' AND x.trader=t.trader
        AND x.event_at>=e.first_buy_at
        AND x.received_at>=pg_catalog.now()-interval '25 seconds'
        AND x.received_at<=pg_catalog.now()+interval '5 seconds'
        AND x.received_at-x.event_at<=interval '25 seconds'
    ) concentration ON t.side='buy' AND t.trader IS NOT NULL
    WHERE t.mint=e.mint
      AND t.event_at>=e.first_buy_at
      AND t.event_at<=pg_catalog.now()+interval '5 seconds'
      AND t.received_at>=pg_catalog.now()-interval '25 seconds'
      AND t.received_at<=pg_catalog.now()+interval '5 seconds'
      AND t.received_at-t.event_at<=interval '25 seconds'
  ) stats
),
momentum_signal AS (
  SELECT
    m.telegram_id,m.mint,m.launch_at,m.entry_at,
    m.entry_price,m.entry_trader,m.max_trade_sol,m.max_slippage_bps,m.first_buy_at
  FROM momentum_base m
  WHERE m.buyers>=greatest(1,coalesce(m.min_buy_count,1))
    AND m.buy_sol>=greatest(0.03::numeric,1.5*m.sell_sol)
    AND (m.buyers=1 OR m.top_buyer_sol<=0.70*m.buy_sol)
    AND m.latest_side='buy'
    AND m.baseline_price>0
    AND m.entry_price BETWEEN m.baseline_price*1.02 AND m.baseline_price*1.40
),
trending_signal AS (
  SELECT e.telegram_id,e.mint,e.launch_at,stats.entry_at,stats.entry_price,
         stats.entry_trader,e.max_trade_sol,e.max_slippage_bps,stats.first_buy_at
  FROM eligible e
  JOIN sniper.launches trend_launch ON trend_launch.mint=e.mint AND trend_launch.source='dexscreener'
  CROSS JOIN LATERAL (
    SELECT
      count(DISTINCT t.trader) FILTER (WHERE t.side='buy' AND t.trader IS NOT NULL AND t.price_sol>0 AND t.sol_amount>=0.001 AND (e.creator IS NULL OR t.trader IS DISTINCT FROM e.creator)) AS buyers,
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side='buy' AND (e.creator IS NULL OR t.trader IS DISTINCT FROM e.creator)),0) AS buy_sol,
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side='sell'),0) AS sell_sol,
      (SELECT coalesce(max(b.buy_sol),0) FROM (SELECT x.trader,sum(x.sol_amount) AS buy_sol FROM sniper.token_trades x WHERE x.mint=e.mint AND x.side='buy' AND x.trader IS NOT NULL AND x.event_at>=pg_catalog.now()-interval '15 seconds' AND x.event_at<=pg_catalog.now()+interval '2 seconds' AND x.received_at>=pg_catalog.now()-interval '5 seconds' AND x.received_at<=pg_catalog.now()+interval '2 seconds' AND x.received_at-x.event_at<=interval '5 seconds' GROUP BY x.trader) b) AS top_buyer_sol,
      (array_agg(t.side ORDER BY t.event_at DESC,t.id DESC))[1] AS latest_side,
      (array_agg(t.event_at ORDER BY t.event_at DESC,t.id DESC))[1] AS entry_at,
      (array_agg(t.price_sol ORDER BY t.event_at DESC,t.id DESC))[1] AS entry_price,
      (array_agg(t.trader ORDER BY t.event_at DESC,t.id DESC))[1] AS entry_trader,
      (array_agg(t.event_at ORDER BY t.event_at,t.id) FILTER (WHERE t.side='buy' AND t.price_sol>0 AND (e.creator IS NULL OR t.trader IS DISTINCT FROM e.creator)))[1] AS first_buy_at,
      (array_agg(t.price_sol ORDER BY t.event_at,t.id) FILTER (WHERE t.side='buy' AND t.price_sol>0 AND (e.creator IS NULL OR t.trader IS DISTINCT FROM e.creator)))[1] AS baseline_price
    FROM sniper.token_trades t
    WHERE t.mint=e.mint AND t.event_at>=pg_catalog.now()-interval '15 seconds' AND t.event_at<=pg_catalog.now()+interval '2 seconds'
      AND t.received_at>=pg_catalog.now()-interval '5 seconds' AND t.received_at<=pg_catalog.now()+interval '2 seconds'
      AND t.received_at-t.event_at<=interval '5 seconds'
      AND (t.side='sell' OR e.creator IS NULL OR t.trader IS DISTINCT FROM e.creator)
  ) stats
  WHERE stats.buyers>=greatest(1,coalesce(e.min_buy_count,1))
    AND stats.buy_sol>=0.03 AND stats.buy_sol>=1.5*stats.sell_sol
    AND (stats.buyers=1 OR stats.top_buyer_sol<=0.70*stats.buy_sol)
    AND stats.latest_side='buy' AND stats.entry_trader IS NOT NULL
    AND stats.baseline_price>0
    AND stats.entry_price BETWEEN stats.baseline_price*1.015 AND stats.baseline_price*1.12
),
-- Extra opt-in path: fresh breadth + net flow; do not reward mechanical volume alone.
-- The first tick is eligible immediately via existing early_signal; no minimum signal age.
impulse_signal AS (
  SELECT b.telegram_id,b.mint,b.launch_at,sig.entry_at,sig.entry_price,sig.entry_trader,
         b.max_trade_sol,b.max_slippage_bps,b.first_buy_at
  FROM first_buy_base b
  JOIN sniper.fast_launch_live_settings f ON f.telegram_id=b.telegram_id AND f.enabled AND f.lot_sol=b.max_trade_sol
  JOIN sniper.launches l ON l.mint=b.mint AND l.pool='pump'
  JOIN sniper.sol_usd_price fx ON fx.singleton_id=1 AND fx.price_usd>0
    AND fx.updated_at>=pg_catalog.now()-interval '60 seconds'
  CROSS JOIN LATERAL (
    SELECT
      (array_agg(r.event_at ORDER BY r.event_at DESC,r.id DESC))[1] AS entry_at,
      (array_agg(r.price_sol ORDER BY r.event_at DESC,r.id DESC))[1] AS entry_price,
      (array_agg(r.market_cap_sol ORDER BY r.event_at DESC,r.id DESC))[1] AS entry_cap_sol,
      (array_agg(r.trader ORDER BY r.event_at DESC,r.id DESC))[1] AS entry_trader,
      (array_agg(r.side ORDER BY r.event_at DESC,r.id DESC))[1] AS latest_side,
      count(*) FILTER (WHERE r.side='buy') AS buys,
      count(DISTINCT r.trader) FILTER (WHERE r.side='buy' AND r.sol_amount>=0.001) AS buyers,
      count(DISTINCT round(r.sol_amount,3)) FILTER (WHERE r.side='buy') AS buy_sizes,
      count(*) FILTER (WHERE r.side='buy' AND r.received_at>=pg_catalog.now()-interval '3 seconds') AS last3_buys,
      count(*) FILTER (WHERE r.side='buy' AND r.received_at<pg_catalog.now()-interval '3 seconds') AS previous2_buys,
      coalesce(sum(r.sol_amount) FILTER (WHERE r.side='buy'),0) AS buy_sol,
      coalesce(sum(r.sol_amount) FILTER (WHERE r.side='sell'),0) AS sell_sol,
      coalesce(max(r.wallet_buy_sol),0) AS top_wallet_sol,
      count(DISTINCT r.trader) FILTER (WHERE r.wallet_buy_count>0 AND r.wallet_sell_count>0) AS two_way_wallets
    FROM (
      SELECT t.*,
             sum(t.sol_amount) FILTER (WHERE t.side='buy') OVER (PARTITION BY t.trader) AS wallet_buy_sol,
             count(*) FILTER (WHERE t.side='buy') OVER (PARTITION BY t.trader) AS wallet_buy_count,
             count(*) FILTER (WHERE t.side='sell') OVER (PARTITION BY t.trader) AS wallet_sell_count
      FROM sniper.token_trades t
      WHERE t.mint=b.mint
        AND t.event_at BETWEEN greatest(b.first_buy_at,pg_catalog.now()-interval '5 seconds') AND pg_catalog.now()
        AND t.received_at BETWEEN pg_catalog.now()-interval '5 seconds' AND pg_catalog.now()
        AND t.received_at-t.event_at BETWEEN interval '-2 seconds' AND interval '5 seconds'
        AND t.sol_amount>0 AND t.token_amount>0 AND t.price_sol>0 AND t.trader IS NOT NULL
        AND (t.side='sell' OR t.trader IS DISTINCT FROM b.creator)
    ) r
  ) sig
  WHERE b.max_trade_sol IN (0.001,0.002,0.01,0.02)
    AND b.first_buy_received_at<=pg_catalog.now()
    AND b.first_buy_received_at-b.first_buy_at BETWEEN interval '-2 seconds' AND interval '5 seconds'
    AND (CASE WHEN b.first_buy_market_cap_sol>0 THEN b.first_buy_market_cap_sol
              WHEN b.first_buy_market_cap_sol IS NULL THEN b.first_buy_price*1000000000 END)*fx.price_usd>0
    AND (CASE WHEN b.first_buy_market_cap_sol>0 THEN b.first_buy_market_cap_sol
              ELSE b.first_buy_price*1000000000 END)*fx.price_usd<=CASE WHEN b.max_trade_sol=0.002 THEN 6000 ELSE 1800 END
    AND (CASE WHEN sig.entry_cap_sol>0 THEN sig.entry_cap_sol
              WHEN sig.entry_cap_sol IS NULL THEN sig.entry_price*1000000000 END)*fx.price_usd>0
    AND (CASE WHEN sig.entry_cap_sol>0 THEN sig.entry_cap_sol
              ELSE sig.entry_price*1000000000 END)*fx.price_usd<=CASE WHEN b.max_trade_sol=0.002 THEN 6000 ELSE 1800 END
    -- Permit the previously profitable small-cost $3k-$6k cohort only
    -- when a fresh independent broad impulse is already visible.
    -- The adverse $1.8k-$3k cohort stays excluded from this expansion.
    AND (
      (CASE WHEN sig.entry_cap_sol>0 THEN sig.entry_cap_sol ELSE sig.entry_price*1000000000 END)*fx.price_usd<=1800
      OR (b.max_trade_sol=0.002
          AND (CASE WHEN sig.entry_cap_sol>0 THEN sig.entry_cap_sol ELSE sig.entry_price*1000000000 END)*fx.price_usd>3000
          AND sig.entry_at>=pg_catalog.now()-interval '2 seconds'
          AND sig.entry_price BETWEEN b.first_buy_price AND b.first_buy_price*1.30
          AND sig.buyers>=greatest(3,coalesce(b.min_buy_count,1))
          AND sig.buy_sol>=greatest(0.75::numeric,2*sig.sell_sol)
          AND sig.two_way_wallets=0)
    )
    AND sig.latest_side='buy'
    AND sig.top_wallet_sol<=0.65*sig.buy_sol
    AND sig.buy_sizes*2>sig.buys AND sig.buyers*2>=sig.buys
    AND (
      -- Conservative coverage for the active 0.001 SOL opt-in:
      -- 8+ real buyers, 3+ SOL in five seconds, buy/sell >=2, fresh tick.
      -- No wait for a full window: qualifying ticks are usable immediately.
      (b.max_trade_sol=0.001
        AND sig.buyers>=greatest(8,coalesce(b.min_buy_count,1))
        AND sig.buy_sol>=greatest(3::numeric,2*sig.sell_sol)
        AND sig.entry_at>=pg_catalog.now()-interval '2 seconds')
      OR
      -- Previous larger-lot impulse conditions are unchanged.
      (b.max_trade_sol IN (0.002,0.01,0.02)
        AND sig.entry_price BETWEEN b.first_buy_price AND b.first_buy_price*1.40
        AND sig.buyers>=greatest(3,coalesce(b.min_buy_count,1))
        AND sig.buy_sol>=greatest(0.03::numeric,1.5*sig.sell_sol)
        AND sig.buy_sol-sig.sell_sol>=0.02
        AND sig.two_way_wallets=0
        AND ((sig.last3_buys>=3 AND sig.last3_buys*2>sig.previous2_buys*3) OR sig.buyers>=4))
    )
),
qualified AS (
  SELECT * FROM early_signal
  UNION ALL
  SELECT m.* FROM momentum_signal m
  WHERE NOT EXISTS (
    SELECT 1 FROM early_signal e
    WHERE e.telegram_id=m.telegram_id AND e.mint=m.mint
  )
  UNION ALL
  SELECT i.* FROM impulse_signal i
  WHERE NOT EXISTS (SELECT 1 FROM early_signal e WHERE e.telegram_id=i.telegram_id AND e.mint=i.mint)
    AND NOT EXISTS (SELECT 1 FROM momentum_signal m WHERE m.telegram_id=i.telegram_id AND m.mint=i.mint)
  UNION ALL
  SELECT t.* FROM trending_signal t
  WHERE NOT EXISTS (SELECT 1 FROM early_signal e WHERE e.telegram_id=t.telegram_id AND e.mint=t.mint)
    AND NOT EXISTS (SELECT 1 FROM momentum_signal m WHERE m.telegram_id=t.telegram_id AND m.mint=t.mint)
    AND NOT EXISTS (SELECT 1 FROM impulse_signal i WHERE i.telegram_id=t.telegram_id AND i.mint=t.mint)
)
,
gated_qualified AS (
  SELECT q.* FROM qualified q
  -- The Pump-specific cap is evaluated once in pump_cap_guarded below.
  -- Preserve the legacy non-Pump / DEX-related policy exactly.
  WHERE EXISTS (SELECT 1 FROM sniper.launches pcap WHERE pcap.mint=q.mint AND pcap.pool='pump')
     OR q.launch_at < pg_catalog.now() - interval '30 minutes'
     OR EXISTS (
       SELECT 1
       FROM sniper.sol_usd_price fx
       JOIN sniper.launches cap_launch ON cap_launch.mint=q.mint
       CROSS JOIN LATERAL (
         SELECT t.price_sol, t.market_cap_sol
         FROM sniper.token_trades t
         WHERE t.mint=q.mint
           AND t.price_sol > 0
           AND t.event_at >= pg_catalog.now() - interval '5 seconds'
           AND t.event_at <= pg_catalog.now() + interval '2 seconds'
           AND t.received_at >= pg_catalog.now() - interval '5 seconds'
           AND t.received_at <= pg_catalog.now() + interval '2 seconds'
           AND t.received_at-t.event_at <= interval '5 seconds'
         ORDER BY t.event_at DESC, t.id DESC
         LIMIT 1
       ) current_trade
       WHERE fx.singleton_id=1
         AND fx.updated_at >= pg_catalog.now() - interval '60 seconds'
         AND fx.price_usd > 0
         AND (
           (current_trade.market_cap_sol > 0
             AND current_trade.market_cap_sol * fx.price_usd <= 2000)
           OR
           (cap_launch.pool='pump'
             AND current_trade.market_cap_sol IS NULL
             AND current_trade.price_sol * 1000000000 * fx.price_usd <= 2000)
           OR (
             -- Opt-in fast launch profile. Keep the original qualification and dispatch gates.
             cap_launch.pool='pump'
             AND (
               q.max_trade_sol IN (0.002,0.01,0.02)
               OR (q.max_trade_sol=0.001 AND EXISTS (
                 SELECT 1 FROM impulse_signal strong_signal
                 WHERE strong_signal.telegram_id=q.telegram_id AND strong_signal.mint=q.mint
                   AND strong_signal.first_buy_at=q.first_buy_at
               ))
             )
             AND (
               CASE WHEN current_trade.market_cap_sol > 0 THEN current_trade.market_cap_sol
                    WHEN current_trade.market_cap_sol IS NULL THEN current_trade.price_sol*1000000000
               END * fx.price_usd
             ) > 2000
             AND (
               CASE WHEN current_trade.market_cap_sol > 0 THEN current_trade.market_cap_sol
                    WHEN current_trade.market_cap_sol IS NULL THEN current_trade.price_sol*1000000000
               END * fx.price_usd
             ) <= 10000
             AND EXISTS (
               SELECT 1
               FROM first_buy_base fb
               JOIN sniper.fast_launch_live_settings f
                 ON f.telegram_id=fb.telegram_id AND f.enabled AND f.lot_sol=q.max_trade_sol
               WHERE fb.telegram_id=q.telegram_id AND fb.mint=q.mint
                 AND fb.first_buy_at=q.first_buy_at
                 AND fb.first_buy_received_at <= pg_catalog.now()
                 AND fb.first_buy_received_at-fb.first_buy_at BETWEEN interval '-2 seconds' AND interval '5 seconds'
                 AND (
                   CASE WHEN fb.first_buy_market_cap_sol > 0 THEN fb.first_buy_market_cap_sol
                        WHEN fb.first_buy_market_cap_sol IS NULL THEN fb.first_buy_price*1000000000
                   END * fx.price_usd
                 ) > 2000
                 AND (
                   CASE WHEN fb.first_buy_market_cap_sol > 0 THEN fb.first_buy_market_cap_sol
                        WHEN fb.first_buy_market_cap_sol IS NULL THEN fb.first_buy_price*1000000000
                   END * fx.price_usd
                 ) <= 10000
             )
           )
         )
     )
)

,
pump_cap_guarded AS (
  SELECT q.*
  FROM gated_qualified q
  JOIN sniper.launches cap_l ON cap_l.mint=q.mint
  WHERE cap_l.pool IS DISTINCT FROM 'pump'
     OR EXISTS (
       SELECT 1
       FROM sniper.sol_usd_price fx
       CROSS JOIN LATERAL (
         SELECT t.price_sol, t.market_cap_sol
         FROM sniper.token_trades t
         WHERE t.mint=q.mint
           AND t.price_sol>0
           AND t.event_at>=pg_catalog.now()-interval '5 seconds'
           AND t.event_at<=pg_catalog.now()+interval '2 seconds'
           AND t.received_at>=pg_catalog.now()-interval '5 seconds'
           AND t.received_at<=pg_catalog.now()+interval '2 seconds'
           AND t.received_at-t.event_at<=interval '5 seconds'
         ORDER BY t.event_at DESC,t.id DESC
         LIMIT 1
       ) current_trade
       WHERE fx.singleton_id=1
         AND fx.updated_at>=pg_catalog.now()-interval '60 seconds'
         AND fx.price_usd>0
         AND (
           (CASE WHEN current_trade.market_cap_sol>0
                 THEN current_trade.market_cap_sol ELSE current_trade.price_sol*1000000000
            END) * fx.price_usd <= 1800
           OR (
             q.max_trade_sol=0.002
             AND (CASE WHEN current_trade.market_cap_sol>0
                       THEN current_trade.market_cap_sol ELSE current_trade.price_sol*1000000000
                  END)*fx.price_usd > 3000
             AND (CASE WHEN current_trade.market_cap_sol>0
                       THEN current_trade.market_cap_sol ELSE current_trade.price_sol*1000000000
                  END)*fx.price_usd <= 6000
             AND EXISTS (
               SELECT 1 FROM impulse_signal i
               WHERE i.telegram_id=q.telegram_id AND i.mint=q.mint
                 AND i.first_buy_at=q.first_buy_at
                 AND i.entry_at>=pg_catalog.now()-interval '2 seconds'
             )
           )
         )
     )
)

-- The first independent purchase still defines a 25-second eligibility window.
-- At dispatch, require an actually recent, independent BUY and reject a material
-- selling wave already in progress. Never carry the last BUY from a completed
-- first-minute aggregation past a newer SELL or a quiet market.
SELECT q.telegram_id,q.mint,q.launch_at,live.entry_at,live.entry_price,
       live.entry_trader,q.max_trade_sol,q.max_slippage_bps
FROM pump_cap_guarded q
JOIN sniper.launches current_launch ON current_launch.mint=q.mint
LEFT JOIN sniper.sol_usd_price quality_fx ON quality_fx.singleton_id=1 AND quality_fx.price_usd>0
  AND quality_fx.updated_at>=pg_catalog.now()-interval '60 seconds'
CROSS JOIN LATERAL (
  SELECT
    (array_agg(t.event_at ORDER BY t.event_at DESC,t.id DESC))[1] entry_at,
    (array_agg(t.price_sol ORDER BY t.event_at DESC,t.id DESC))[1] entry_price,
    (array_agg(t.trader ORDER BY t.event_at DESC,t.id DESC))[1] entry_trader,
    (array_agg(t.side ORDER BY t.event_at DESC,t.id DESC))[1] latest_side,
    coalesce(sum(t.sol_amount) FILTER (WHERE t.side='buy'
      AND (current_launch.creator IS NULL OR t.trader IS DISTINCT FROM current_launch.creator)),0) buy_sol,
    coalesce(sum(t.sol_amount) FILTER (WHERE t.side='sell'),0) sell_sol,
    -- Arrival-time-safe market-quality features; keep the original sell-pressure stats.
    count(DISTINCT t.trader) FILTER (WHERE t.side='buy' AND t.trader IS NOT NULL
      AND t.trader IS DISTINCT FROM current_launch.creator AND t.sol_amount>=0.001
      AND t.received_at<=pg_catalog.now() AND t.received_at-t.event_at<=interval '5 seconds') quality_buyers,
    coalesce(sum(t.sol_amount) FILTER (WHERE t.side='buy' AND t.trader IS NOT NULL
      AND t.trader IS DISTINCT FROM current_launch.creator
      AND t.received_at<=pg_catalog.now() AND t.received_at-t.event_at<=interval '5 seconds'),0) quality_buy_sol,
    max(t.event_at) FILTER (WHERE t.trader IS NOT NULL AND t.received_at<=pg_catalog.now()
      AND t.received_at-t.event_at<=interval '5 seconds') quality_latest_at,
    (array_agg(t.market_cap_sol ORDER BY t.event_at DESC,t.id DESC)
      FILTER (WHERE t.trader IS NOT NULL AND t.received_at<=pg_catalog.now()
        AND t.received_at-t.event_at<=interval '5 seconds'))[1] quality_cap_sol,
    (array_agg(t.price_sol ORDER BY t.event_at DESC,t.id DESC)
      FILTER (WHERE t.trader IS NOT NULL AND t.received_at<=pg_catalog.now()
        AND t.received_at-t.event_at<=interval '5 seconds'))[1] quality_price_sol
  FROM sniper.token_trades t
  WHERE t.mint=q.mint
    AND t.event_at>=greatest(q.first_buy_at,pg_catalog.now()-interval '5 seconds')
    AND t.event_at<=pg_catalog.now()
    AND t.received_at>=pg_catalog.now()-interval '5 seconds'
    AND t.received_at<=pg_catalog.now()+interval '5 seconds'
    AND t.price_sol>0 AND t.sol_amount>0 AND t.token_amount>0
) live
WHERE live.latest_side='buy'
  AND live.entry_trader IS NOT NULL
  AND (current_launch.creator IS NULL OR live.entry_trader IS DISTINCT FROM current_launch.creator)
  AND NOT (live.sell_sol>=0.20 AND live.sell_sol>=1.5*greatest(live.buy_sol,0.001))
  -- Targeted loss-pattern exclusions for the enabled experimental profile.
  -- Fresh strong demand is not delayed; small-lot cap rules are unchanged.
  AND (
    NOT EXISTS (
      SELECT 1 FROM sniper.fast_launch_live_settings quality_profile
      WHERE quality_profile.telegram_id=q.telegram_id AND quality_profile.enabled
        AND quality_profile.lot_sol=q.max_trade_sol
    )
    OR (
      -- Weak flow plus a single buyer, or at most two buyers with a stale tick.
      NOT (live.quality_buyers<=2 AND live.quality_buy_sol<0.2
        AND (live.quality_buyers<=1
          OR coalesce(live.quality_latest_at,live.entry_at)<pg_catalog.now()-interval '2 seconds'))
      -- The adverse $4k-$6k / <3 SOL cohort was concentrated in >=0.01 SOL orders.
      -- Unknown market capitalization must not be guessed for non-Pump pools.
      AND NOT (q.max_trade_sol>=0.01 AND live.quality_buy_sol<3
        AND coalesce((
          CASE WHEN live.quality_cap_sol>0 THEN live.quality_cap_sol
            WHEN current_launch.pool='pump' AND live.quality_cap_sol IS NULL
              THEN live.quality_price_sol*1000000000
          END * quality_fx.price_usd
        )>4000 AND (
          CASE WHEN live.quality_cap_sol>0 THEN live.quality_cap_sol
            WHEN current_launch.pool='pump' AND live.quality_cap_sol IS NULL
              THEN live.quality_price_sol*1000000000
          END * quality_fx.price_usd
        )<=6000,false))
    )
  )
ORDER BY
  CASE WHEN current_launch.pool='pump' AND live.quality_buyers>=3
          AND live.quality_buy_sol>=greatest(0.75::numeric,2*live.sell_sol)
       THEN 0 ELSE 1 END,
  q.first_buy_at DESC, live.entry_at DESC, q.mint ASC
LIMIT 100;
$function$
;
