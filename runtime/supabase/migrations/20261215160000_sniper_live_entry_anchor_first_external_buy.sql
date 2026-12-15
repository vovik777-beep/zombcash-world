-- Anchor the live entry window to the first qualifying external BUY,
-- not the token creation event. This tolerates late first activity and
-- prevents launch-time gaps from consuming the user's buy window.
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
    first_buy.first_buy_at,
    stats.last_event_at,
    stats.last_price,
    stats.last_trader,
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
   AND l.event_at <= pg_catalog.now()
  CROSS JOIN LATERAL (
    SELECT
      t.event_at AS first_buy_at,
      t.price_sol AS first_buy_price,
      t.trader AS first_buy_trader,
      t.sol_amount AS first_buy_sol
    FROM sniper.token_trades t
    WHERE t.mint = l.mint
      AND t.side = 'buy'
      AND t.price_sol > 0
      AND t.sol_amount >= 0.01
      AND (l.creator IS NULL OR t.trader IS DISTINCT FROM l.creator)
    ORDER BY t.event_at ASC, t.id ASC
    LIMIT 1
  ) first_buy
  CROSS JOIN LATERAL (
    SELECT
      count(*) AS trade_count,
      count(*) FILTER (WHERE t.side = 'buy') AS buy_count,
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side = 'buy'), 0) AS buy_sol,
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side = 'sell'), 0) AS sell_sol,
      (array_agg(t.price_sol ORDER BY t.event_at DESC, t.id DESC))[1] AS last_price,
      (array_agg(t.side ORDER BY t.event_at DESC, t.id DESC))[1] AS last_side,
      (array_agg(t.event_at ORDER BY t.event_at DESC, t.id DESC))[1] AS last_event_at,
      max(t.received_at) AS last_received_at,
      (array_agg(t.trader ORDER BY t.event_at DESC, t.id DESC))[1] AS last_trader
    FROM sniper.token_trades t
    WHERE t.mint = l.mint
      AND t.price_sol > 0
      AND t.event_at >= first_buy.first_buy_at
      AND t.event_at <= first_buy.first_buy_at
        + pg_catalog.make_interval(secs => s.buy_window_seconds)
  ) stats
  WHERE s.mode = 'live'
    AND s.enabled = true
    AND s.live_armed = true
    AND s.live_confirmed_at IS NOT NULL
    -- First external buy starts the window. Wait for the next trade(s) to
    -- confirm direction, while keeping the existing momentum and risk gates.
    AND stats.trade_count BETWEEN 2 AND 6
    AND stats.buy_count >= 2
    AND first_buy.first_buy_at IS NOT NULL
    AND first_buy.first_buy_sol >= 0.01
    AND (l.creator IS NULL OR first_buy.first_buy_trader IS DISTINCT FROM l.creator)
    AND stats.last_side = 'buy'
    AND stats.buy_sol >= stats.sell_sol * 2
    AND stats.last_event_at IS NOT NULL
    AND stats.last_received_at >= pg_catalog.now() - interval '40 seconds'
    AND stats.last_received_at <= pg_catalog.now() + interval '5 seconds'
    AND stats.last_event_at <= pg_catalog.now() + interval '5 seconds'
    AND first_buy.first_buy_price IS NOT NULL
    AND stats.last_price <= first_buy.first_buy_price * 1.12
    AND (
      NOT s.require_socials
      OR EXISTS (
        SELECT 1
        FROM sniper.token_social_status ss
        WHERE ss.mint = l.mint
          AND ss.has_socials IS TRUE
      )
    )
    AND NOT EXISTS (
      SELECT 1
      FROM sniper.positions p
      WHERE p.telegram_id = s.telegram_id
        AND p.mint = l.mint
    )
    AND NOT EXISTS (
      SELECT 1
      FROM sniper.live_orders o
      WHERE o.telegram_id = s.telegram_id
        AND o.mint = l.mint
        AND o.side = 'buy'
    )
    AND (
      SELECT count(*)
      FROM sniper.positions p
      WHERE p.telegram_id = s.telegram_id
        AND p.status IN ('buy_pending', 'open', 'sell_pending')
    ) + (
      SELECT count(*)
      FROM sniper.live_orders o
      WHERE o.telegram_id = s.telegram_id
        AND o.side = 'buy'
        AND (
          o.status IN ('prepared', 'broadcasting', 'submitted', 'unknown')
          OR (
            o.status = 'confirmed'
            AND NOT EXISTS (
              SELECT 1
              FROM sniper.live_order_fills f
              WHERE f.order_id = o.id
            )
          )
        )
    ) < s.max_open_positions
    AND NOT (
      s.max_daily_loss_sol > 0
      AND abs(least(0, coalesce((
        SELECT sum(p.net_pnl_sol) FILTER (WHERE p.net_pnl_sol < 0)
        FROM sniper.positions p
        WHERE p.telegram_id = s.telegram_id
          AND p.status = 'closed'
          AND p.closed_at >= pg_catalog.date_trunc('day', pg_catalog.now())
      ), 0))) >= s.max_daily_loss_sol
    )
    AND NOT (
      s.creator_policy = 'first'
      AND l.creator IS NOT NULL
      AND (
        SELECT count(*)
        FROM sniper.launches history
        WHERE history.creator = l.creator
      ) > 1
    )
    AND NOT (
      s.creator_policy = 'repeat'
      AND (
        l.creator IS NULL
        OR (
          SELECT count(*)
          FROM sniper.launches history
          WHERE history.creator = l.creator
        ) <= 1
      )
    )
  ORDER BY first_buy.first_buy_at ASC
  LIMIT 100;
$function$;
