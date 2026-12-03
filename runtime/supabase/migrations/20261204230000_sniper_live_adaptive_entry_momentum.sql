-- Use ingestion time for freshness because Shrine batches events with second-level
-- event timestamps and can deliver them tens of seconds after the on-chain event.
-- Evaluate the launch during its active buy window; do not wait until it has expired.
-- Keep event_at for launch-window membership and chronological price movement.
-- Use the newest ingestion timestamp independently of event ordering: delayed or
-- out-of-order batches must not make a currently active mint look stale.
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
    l.event_at,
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
    ON l.event_at >= pg_catalog.now() - pg_catalog.make_interval(secs => s.buy_window_seconds)
   AND l.event_at <= pg_catalog.now()
  CROSS JOIN LATERAL (
    SELECT
      count(*) FILTER (WHERE t.side = 'buy') AS buy_count,
      count(DISTINCT t.trader) FILTER (WHERE t.side = 'buy' AND t.trader IS NOT NULL) AS distinct_buyers,
      count(*) FILTER (WHERE t.side = 'sell') AS sell_count,
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side = 'buy'), 0) AS buy_sol,
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side = 'sell'), 0) AS sell_sol,
      (array_agg(t.price_sol ORDER BY t.event_at ASC, t.id ASC))[1] AS first_price,
      (array_agg(t.price_sol ORDER BY t.event_at DESC, t.id DESC))[1] AS last_price,
      (array_agg(t.side ORDER BY t.event_at DESC, t.id DESC))[1] AS last_side,
      (array_agg(t.event_at ORDER BY t.event_at DESC, t.id DESC))[1] AS last_event_at,
      max(t.received_at) AS last_received_at,
      (array_agg(t.trader ORDER BY t.event_at DESC, t.id DESC))[1] AS last_trader,
      max(t.price_sol) AS peak_price
    FROM sniper.token_trades t
    WHERE t.mint = l.mint
      AND t.price_sol > 0
      AND t.event_at >= l.event_at
      AND t.event_at <= l.event_at + pg_catalog.make_interval(secs => s.buy_window_seconds)
  ) stats
  WHERE s.mode = 'live'
    AND s.enabled = true
    AND s.live_armed = true
    AND s.live_confirmed_at IS NOT NULL
    AND stats.buy_count >= greatest(1, s.min_buy_count)
    AND stats.distinct_buyers >= 3
    AND stats.buy_count > stats.sell_count
    AND stats.buy_sol > stats.sell_sol
    AND stats.last_side = 'buy'
    AND stats.last_event_at IS NOT NULL
    -- Do not cap total launch-window appreciation: that rejects fast, broad
    -- adoption before the short-window confirmation can evaluate current risk.
    -- The 15-second price-rise cap and peak-retention checks below remain active.
    -- Freshness is based on the newest ingestion, not event ordering.
    -- Source event timestamps are still constrained to the launch's buy window.
    AND stats.last_received_at >= pg_catalog.now() - interval '30 seconds'
    AND stats.last_received_at <= pg_catalog.now() + interval '5 seconds'
    AND stats.last_event_at <= pg_catalog.now() + interval '5 seconds'
    AND stats.first_price IS NOT NULL
    AND stats.last_price > stats.first_price
    AND stats.last_price >= stats.peak_price * 0.90
    -- The short momentum confirmation also uses receipt time, so delayed
    -- Shrine batches do not appear to have zero trades in the last 15 seconds.
    AND (
      SELECT count(*)
      FROM sniper.token_trades t
      WHERE t.mint = l.mint
        AND t.price_sol > 0
        AND t.event_at >= l.event_at
        AND t.event_at <= l.event_at + pg_catalog.make_interval(secs => s.buy_window_seconds)
        AND t.received_at >= pg_catalog.now() - interval '15 seconds'
        AND t.received_at <= pg_catalog.now() + interval '5 seconds'
    ) >= 2
    AND (
      SELECT (array_agg(t.price_sol ORDER BY t.received_at DESC, t.id DESC))[1]
      FROM sniper.token_trades t
      WHERE t.mint = l.mint
        AND t.price_sol > 0
        AND t.event_at >= l.event_at
        AND t.event_at <= l.event_at + pg_catalog.make_interval(secs => s.buy_window_seconds)
        AND t.received_at >= pg_catalog.now() - interval '15 seconds'
        AND t.received_at <= pg_catalog.now() + interval '5 seconds'
    ) <= (
      SELECT (array_agg(t.price_sol ORDER BY t.received_at ASC, t.id ASC))[1] * 1.25
      FROM sniper.token_trades t
      WHERE t.mint = l.mint
        AND t.price_sol > 0
        AND t.event_at >= l.event_at
        AND t.event_at <= l.event_at + pg_catalog.make_interval(secs => s.buy_window_seconds)
        AND t.received_at >= pg_catalog.now() - interval '15 seconds'
        AND t.received_at <= pg_catalog.now() + interval '5 seconds'
    )
    AND (
      SELECT (array_agg(t.price_sol ORDER BY t.received_at DESC, t.id DESC))[1]
      FROM sniper.token_trades t
      WHERE t.mint = l.mint
        AND t.price_sol > 0
        AND t.event_at >= l.event_at
        AND t.event_at <= l.event_at + pg_catalog.make_interval(secs => s.buy_window_seconds)
        AND t.received_at >= pg_catalog.now() - interval '15 seconds'
        AND t.received_at <= pg_catalog.now() + interval '5 seconds'
    ) >= (
      SELECT max(t.price_sol) * 0.90
      FROM sniper.token_trades t
      WHERE t.mint = l.mint
        AND t.price_sol > 0
        AND t.event_at >= l.event_at
        AND t.event_at <= l.event_at + pg_catalog.make_interval(secs => s.buy_window_seconds)
        AND t.received_at >= pg_catalog.now() - interval '15 seconds'
        AND t.received_at <= pg_catalog.now() + interval '5 seconds'
    )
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
      AND (SELECT count(*) FROM sniper.launches history WHERE history.creator = l.creator) > 1
    )
    AND NOT (
      s.creator_policy = 'repeat'
      AND (
        l.creator IS NULL
        OR (SELECT count(*) FROM sniper.launches history WHERE history.creator = l.creator) <= 1
      )
    )
  ORDER BY l.event_at ASC
  LIMIT 100;
$function$;
