-- Prefer the freshest qualifying first-buy signal. The previous ASC ordering
-- caused the bounded candidate batch to spend its time on the oldest launches.
CREATE INDEX IF NOT EXISTS token_trades_live_entry_first_buy_idx
ON sniper.token_trades (mint, event_at, id)
WHERE side = 'buy' AND price_sol > 0 AND sol_amount >= 0.005;

CREATE OR REPLACE FUNCTION public.sniper_live_entry_candidates()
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
  SELECT
    s.telegram_id,
    l.mint,
    first_buy.first_buy_at,
    first_buy.first_buy_at,
    first_buy.first_buy_price,
    first_buy.first_buy_trader,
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
      t.event_at AS first_buy_at,
      t.received_at AS first_buy_received_at,
      t.price_sol AS first_buy_price,
      t.trader AS first_buy_trader,
      t.sol_amount AS first_buy_sol
    FROM sniper.token_trades t
    WHERE t.mint = l.mint
      AND t.side = 'buy'
      AND t.price_sol > 0
      AND t.sol_amount >= 0.005
      AND (l.creator IS NULL OR t.trader IS DISTINCT FROM l.creator)
    ORDER BY t.event_at ASC, t.id ASC
    LIMIT 1
  ) first_buy
  WHERE s.mode = 'live'
    AND s.enabled = true
    AND s.live_armed = true
    AND s.live_confirmed_at IS NOT NULL
    AND first_buy.first_buy_at >= pg_catalog.now()
        - pg_catalog.make_interval(secs => greatest(1, least(coalesce(s.buy_window_seconds, 60), 120)))
    AND first_buy.first_buy_received_at >= pg_catalog.now()
        - pg_catalog.make_interval(secs => greatest(1, least(coalesce(s.buy_window_seconds, 60), 120)))
    AND first_buy.first_buy_received_at <= pg_catalog.now() + interval '5 seconds'
    AND first_buy.first_buy_at <= pg_catalog.now() + interval '5 seconds'
    AND first_buy.first_buy_sol >= 0.005
    AND (l.creator IS NULL OR first_buy.first_buy_trader IS DISTINCT FROM l.creator)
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
  ORDER BY first_buy.first_buy_at DESC
  LIMIT 100;
$function$;
