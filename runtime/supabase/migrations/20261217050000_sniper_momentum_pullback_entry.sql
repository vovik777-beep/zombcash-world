-- Momentum + pullback + reclaim entry.
-- This replaces "buy the first qualifying external buy" with a confirmed
-- multi-buyer setup. Live remains separately gated by live_armed.
CREATE OR REPLACE FUNCTION public.sniper_live_entry_candidates()
RETURNS TABLE(
  telegram_id bigint,
  mint text,
  launch_at timestamp with time zone,
  entry_at timestamp with time zone,
  entry_price_sol numeric,
  entry_trader text,
  max_trade_sol numeric,
  max_slippage_bps integer
)
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $function$
  SELECT
    s.telegram_id,
    l.mint,
    l.event_at AS launch_at,
    flow.latest_at AS entry_at,
    flow.latest_price AS entry_price_sol,
    flow.latest_trader AS entry_trader,
    s.max_trade_sol,
    s.max_slippage_bps
  FROM sniper.user_settings s
  JOIN sniper.wallets w
    ON w.telegram_id = s.telegram_id
   AND w.status = 'active'
   AND w.custody_mode = 'managed'
   AND w.vault_secret_id IS NOT NULL
  JOIN sniper.launches l
    ON l.received_at >= pg_catalog.now() - interval '24 hours'
   AND l.event_at <= pg_catalog.now() + interval '5 seconds'
  CROSS JOIN LATERAL (
    SELECT
      count(*) FILTER (WHERE t.side = 'buy') AS buy_count,
      count(*) FILTER (WHERE t.side = 'sell') AS sell_count,
      count(DISTINCT t.trader) FILTER (
        WHERE t.side = 'buy' AND t.trader IS NOT NULL
          AND (l.creator IS NULL OR t.trader IS DISTINCT FROM l.creator)
      ) AS independent_buyers,
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side = 'buy'), 0) AS buy_sol,
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side = 'sell'), 0) AS sell_sol,
      max(t.price_sol) FILTER (
        WHERE t.event_at < latest.latest_at - interval '5 seconds'
          AND t.event_at >= latest.latest_at - interval '60 seconds'
      ) AS pullback_peak,
      min(t.price_sol) FILTER (
        WHERE t.event_at < latest.latest_at
          AND t.event_at >= latest.latest_at - interval '20 seconds'
      ) AS pullback_low,
      latest.latest_at,
      latest.latest_price,
      latest.latest_trader,
      latest.latest_side,
      latest.latest_curve_sol
    FROM sniper.token_trades t
    CROSS JOIN LATERAL (
      SELECT
        x.event_at AS latest_at,
        x.price_sol AS latest_price,
        x.trader AS latest_trader,
        x.side AS latest_side,
        x.v_sol_in_bonding_curve AS latest_curve_sol
      FROM sniper.token_trades x
      WHERE x.mint = l.mint
        AND x.event_at >= l.event_at
        AND x.event_at <= pg_catalog.now() + interval '5 seconds'
      ORDER BY x.event_at DESC, x.id DESC
      LIMIT 1
    ) latest
    WHERE t.mint = l.mint
      AND t.event_at >= greatest(l.event_at, latest.latest_at - interval '60 seconds')
      AND t.event_at <= latest.latest_at
      AND t.price_sol > 0
      AND (l.creator IS NULL OR t.trader IS DISTINCT FROM l.creator)
    GROUP BY latest.latest_at, latest.latest_price, latest.latest_trader, latest.latest_side, latest.latest_curve_sol
  ) flow
  WHERE s.mode = 'live'
    AND s.enabled = true
    AND s.live_armed = true
    AND s.live_confirmed_at IS NOT NULL
    -- Give the token time to form an impulse and pullback, but do not chase
    -- launches after the configured freshness window (hard-capped at 120s).
    AND l.event_at >= pg_catalog.now()
        - pg_catalog.make_interval(secs => greatest(30, least(coalesce(s.buy_window_seconds, 120), 120)))
    AND l.received_at >= pg_catalog.now()
        - pg_catalog.make_interval(secs => greatest(30, least(coalesce(s.buy_window_seconds, 120), 120)))
    AND flow.latest_at >= pg_catalog.now() - interval '8 seconds'
    AND flow.latest_side = 'buy'
    AND flow.latest_price > 0
    -- Tradable curve liquidity and real independent demand.
    AND coalesce(flow.latest_curve_sol, 0) >= 5
    AND flow.buy_count >= 5
    AND flow.independent_buyers >= 3
    AND flow.buy_sol >= 0.03
    AND flow.buy_sol >= greatest(flow.sell_sol * 1.5, 0.015)
    -- Pullback must be visible, then price must reclaim from its local low
    -- and recover close to the short-term impulse high.
    AND flow.pullback_peak IS NOT NULL
    AND flow.pullback_low IS NOT NULL
    AND flow.pullback_low <= flow.pullback_peak * 0.985
    AND flow.latest_price >= flow.pullback_low * 1.02
    AND flow.latest_price >= flow.pullback_peak * 0.98
    AND (l.creator IS NULL OR flow.latest_trader IS DISTINCT FROM l.creator)
    AND (
      NOT s.require_socials
      OR EXISTS (
        SELECT 1 FROM sniper.token_social_status ss
        WHERE ss.mint = l.mint AND ss.has_socials IS TRUE
      )
    )
    AND NOT EXISTS (
      SELECT 1 FROM sniper.positions p
      WHERE p.telegram_id = s.telegram_id AND p.mint = l.mint
    )
    AND NOT EXISTS (
      SELECT 1 FROM sniper.live_orders o
      WHERE o.telegram_id = s.telegram_id
        AND o.mint = l.mint
        AND o.side = 'buy'
        AND o.status IN ('prepared', 'broadcasting', 'submitted', 'unknown')
    )
    AND (
      SELECT count(*) FROM sniper.positions p
      WHERE p.telegram_id = s.telegram_id
        AND p.status IN ('buy_pending', 'open', 'sell_pending')
    ) + (
      SELECT count(*) FROM sniper.live_orders o
      WHERE o.telegram_id = s.telegram_id
        AND o.side = 'buy'
        AND (
          o.status IN ('prepared', 'broadcasting', 'submitted', 'unknown')
          OR (
            o.status = 'confirmed'
            AND NOT EXISTS (
              SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id = o.id
            )
          )
        )
    ) < s.max_open_positions
    AND NOT (
      s.creator_policy = 'first'
      AND l.creator IS NOT NULL
      AND (SELECT count(*) FROM sniper.launches history WHERE history.creator = l.creator) > 1
    )
    AND NOT (
      s.creator_policy = 'repeat'
      AND (
        l.creator IS NULL
        OR (SELECT count(*) FROM sniper.launches history WHERE history.creator = l.creator) <= 1
      )
    )
  ORDER BY flow.latest_at DESC
  LIMIT 20;
$function$;
