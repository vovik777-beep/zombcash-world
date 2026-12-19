-- Widen the DEX momentum sampling window while retaining independent-buyer and
-- concentration safeguards. This prevents active tokens being discarded solely
-- because their buys are spread across a few more seconds or wallets make
-- multiple fills of similar sizes.
CREATE OR REPLACE FUNCTION public.sniper_live_dex_entry_candidates()
RETURNS TABLE(
  telegram_id bigint,
  mint text,
  launch_at timestamptz,
  entry_at timestamptz,
  entry_price_sol numeric,
  entry_trader text,
  max_trade_sol numeric,
  max_slippage_bps integer
)
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $function$
WITH active_signals AS MATERIALIZED (
  SELECT d.*,l.creator,l.event_at AS launch_event,l.is_mayhem
  FROM sniper.dex_signal_observations d
  LEFT JOIN sniper.launches l ON l.mint=d.mint
  WHERE d.observed_at BETWEEN pg_catalog.now()-interval '45 seconds' AND pg_catalog.now()
    AND d.liquidity_usd>=5000 AND d.volume_h1_usd>=5000
),
market AS MATERIALIZED (
  SELECT d.*,f.*,
    (SELECT t.market_cap_sol*sp.price_usd
       FROM sniper.token_trades t
       CROSS JOIN LATERAL (
         SELECT price_usd FROM sniper.sol_usd_price
         WHERE price_usd>0 ORDER BY updated_at DESC LIMIT 1
       ) sp
      WHERE t.mint=d.mint AND t.market_cap_sol>0
        AND t.event_at BETWEEN pg_catalog.now()-interval '15 seconds' AND pg_catalog.now()
      ORDER BY t.event_at DESC,t.id DESC LIMIT 1) AS market_cap_usd
  FROM active_signals d
  CROSS JOIN LATERAL (
    SELECT
      count(DISTINCT t.trader) FILTER (WHERE t.side='buy' AND t.trader IS DISTINCT FROM d.creator AND t.sol_amount>=0.001) AS buyers,
      count(*) FILTER (WHERE t.side='buy' AND t.trader IS DISTINCT FROM d.creator) AS buys,
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side='buy' AND t.trader IS DISTINCT FROM d.creator),0) AS buy_sol,
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side='sell'),0) AS sell_sol,
      coalesce(max(t.wallet_buy),0) AS top_buy,
      (array_agg(t.event_at ORDER BY t.event_at DESC,t.id DESC))[1] AS last_at,
      (array_agg(t.side ORDER BY t.event_at DESC,t.id DESC))[1] AS last_side,
      (array_agg(t.trader ORDER BY t.event_at DESC,t.id DESC))[1] AS last_trader,
      (array_agg(t.price_sol ORDER BY t.event_at DESC,t.id DESC))[1] AS last_price,
      min(t.event_at) FILTER (WHERE t.side='buy' AND t.trader IS DISTINCT FROM d.creator) AS first_buy_at,
      (array_agg(t.price_sol ORDER BY t.event_at,t.id) FILTER (WHERE t.side='buy' AND t.trader IS DISTINCT FROM d.creator))[1] AS initial_buy_price
    FROM (
      SELECT t.*,
        sum(t.sol_amount) FILTER (WHERE t.side='buy' AND t.trader IS DISTINCT FROM d.creator)
          OVER (PARTITION BY t.trader) AS wallet_buy
      FROM sniper.token_trades t
      WHERE t.mint=d.mint
        AND t.event_at BETWEEN pg_catalog.now()-interval '12 seconds' AND pg_catalog.now()
        AND t.received_at BETWEEN pg_catalog.now()-interval '15 seconds' AND pg_catalog.now()
        AND t.received_at-t.event_at BETWEEN interval '-2 seconds' AND interval '10 seconds'
        AND t.price_sol>0 AND t.sol_amount>0 AND t.token_amount>0 AND t.trader IS NOT NULL
    ) t
  ) f
  WHERE f.buyers>=2
    AND f.buy_sol>=greatest(0.3::numeric,1.5*f.sell_sol)
    AND f.top_buy<=0.65*f.buy_sol
    AND f.last_side='buy'
    AND f.last_trader IS DISTINCT FROM d.creator
    AND f.last_at>=pg_catalog.now()-interval '4 seconds'
    AND f.initial_buy_price>0
    AND f.last_price BETWEEN f.initial_buy_price*1.005 AND f.initial_buy_price*1.12
)
SELECT s.telegram_id,d.mint,coalesce(c.closed_at,d.launch_event,d.observed_at),
       d.last_at,d.last_price,d.last_trader,s.max_trade_sol,s.max_slippage_bps
FROM sniper.dex_live_settings opt
JOIN sniper.user_settings s ON s.telegram_id=opt.telegram_id
JOIN sniper.wallets w ON w.telegram_id=s.telegram_id
  AND w.status='active' AND w.custody_mode='managed' AND w.vault_secret_id IS NOT NULL
CROSS JOIN market d
LEFT JOIN LATERAL (
  SELECT max(p.closed_at) AS closed_at FROM sniper.positions p
  WHERE p.telegram_id=s.telegram_id AND p.mint=d.mint AND p.status='closed'
) c ON true
WHERE opt.enabled AND s.enabled AND s.live_armed AND s.mode='live'
  AND s.live_confirmed_at IS NOT NULL AND s.max_trade_sol>0 AND s.max_trade_sol<=opt.max_lot_sol
  AND d.buyers>=greatest(2,coalesce(s.min_buy_count,1))
  AND (NOT s.exclude_mayhem OR d.is_mayhem IS NOT TRUE)
  AND (NOT s.require_socials OR EXISTS (
    SELECT 1 FROM sniper.token_social_status ss WHERE ss.mint=d.mint AND ss.has_socials IS TRUE
  ))
  AND NOT (s.creator_policy='first' AND (d.creator IS NULL OR
    (SELECT count(*) FROM sniper.launches h WHERE h.creator=d.creator)>1))
  AND NOT (s.creator_policy='repeat' AND (d.creator IS NULL OR
    (SELECT count(*) FROM sniper.launches h WHERE h.creator=d.creator)<=1))
  AND (c.closed_at IS NULL OR (opt.allow_reentry AND d.first_buy_at>c.closed_at))
  AND NOT EXISTS (
    SELECT 1 FROM (
      SELECT p.net_pnl_sol,p.closed_at FROM sniper.positions p
      WHERE p.telegram_id=s.telegram_id AND p.mint=d.mint
        AND p.status='closed' AND p.closed_at IS NOT NULL
      ORDER BY p.closed_at DESC,p.id DESC LIMIT 2
    ) recent
    HAVING count(*)=2 AND bool_and(coalesce(recent.net_pnl_sol,0)<0)
      AND max(recent.closed_at)>pg_catalog.now()-interval '5 minutes'
  )
  AND NOT EXISTS (
    SELECT 1 FROM sniper.positions p WHERE p.telegram_id=s.telegram_id
      AND p.mint=d.mint AND p.status IN ('buy_pending','open','sell_pending','parked')
  )
  AND NOT EXISTS (
    SELECT 1 FROM sniper.live_orders o WHERE o.telegram_id=s.telegram_id AND o.mint=d.mint AND o.side='buy'
      AND (o.status IN ('prepared','broadcasting','submitted','unknown')
        OR (o.status='confirmed' AND NOT EXISTS (SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id)))
  )
  AND NOT EXISTS (
    SELECT 1 FROM sniper.dex_entry_orders r WHERE r.telegram_id=s.telegram_id
      AND r.mint=d.mint AND r.cycle_at=coalesce(c.closed_at,'epoch'::timestamptz)
  )
  AND (
    (SELECT count(*) FROM sniper.positions p WHERE p.telegram_id=s.telegram_id
      AND p.status IN ('buy_pending','open','sell_pending'))
    +
    (SELECT count(*) FROM sniper.live_orders o WHERE o.telegram_id=s.telegram_id AND o.side='buy'
      AND (o.status IN ('prepared','broadcasting','submitted','unknown')
        OR (o.status='confirmed' AND NOT EXISTS (SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id))))
  )<s.max_open_positions
ORDER BY CASE WHEN d.market_cap_usd BETWEEN 100000 AND 150000 THEN 0 ELSE 1 END,
         d.last_at DESC,d.buy_sol-d.sell_sol DESC,d.mint
LIMIT 50;
$function$;