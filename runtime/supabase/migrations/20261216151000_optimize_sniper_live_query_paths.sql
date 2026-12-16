-- Target the three Live SQL paths that PostgreSQL has been cancelling:
-- first-external-buy candidate discovery, open-position mint listing, and
-- blocked-sell reconciliation. No position/order rows or user settings change.

CREATE INDEX IF NOT EXISTS token_trades_live_recent_buy_idx
  ON sniper.token_trades (event_at, mint)
  INCLUDE (received_at, price_sol, sol_amount, trader)
  WHERE side = 'buy' AND price_sol > 0 AND sol_amount >= 0.001;

CREATE INDEX IF NOT EXISTS token_trades_live_first_buy_idx
  ON sniper.token_trades (mint, event_at, id)
  INCLUDE (received_at, price_sol, sol_amount, trader)
  WHERE side = 'buy' AND price_sol > 0 AND sol_amount >= 0.001;

CREATE INDEX IF NOT EXISTS launches_creator_idx
  ON sniper.launches (creator)
  WHERE creator IS NOT NULL;

CREATE INDEX IF NOT EXISTS positions_user_mint_idx
  ON sniper.positions (telegram_id, mint);

CREATE INDEX IF NOT EXISTS positions_open_mint_idx
  ON sniper.positions (mint)
  WHERE status = 'open';

CREATE INDEX IF NOT EXISTS live_orders_sell_blocked_idx
  ON sniper.live_orders (telegram_id, mint, id)
  WHERE side = 'sell'
    AND (
      status IN ('prepared', 'broadcasting', 'submitted', 'unknown')
      OR (status = 'confirmed' AND signature IS NOT NULL)
    );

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
WITH live_users AS MATERIALIZED (
  SELECT
    s.telegram_id,
    s.max_trade_sol,
    s.max_slippage_bps,
    s.max_open_positions,
    s.creator_policy,
    s.require_socials
  FROM sniper.user_settings s
  JOIN sniper.wallets w
    ON w.telegram_id = s.telegram_id
   AND w.status = 'active'
   AND w.custody_mode = 'managed'
   AND w.vault_secret_id IS NOT NULL
  WHERE s.mode = 'live'
    AND s.enabled = true
    AND s.live_armed = true
    AND s.live_confirmed_at IS NOT NULL
),
recent_buy_mints AS MATERIALIZED (
  SELECT DISTINCT t.mint
  FROM sniper.token_trades t
  WHERE t.side = 'buy'
    AND t.price_sol > 0
    AND t.sol_amount >= 0.001
    AND t.event_at >= pg_catalog.now() - interval '15 seconds'
    AND t.event_at <= pg_catalog.now() + interval '5 seconds'
    AND t.received_at >= pg_catalog.now() - interval '15 seconds'
    AND t.received_at <= pg_catalog.now() + interval '5 seconds'
    AND t.received_at - t.event_at <= interval '5 seconds'
),
candidate_mints AS MATERIALIZED (
  SELECT
    l.mint,
    l.creator,
    first_buy.first_buy_at,
    first_buy.first_buy_received_at,
    first_buy.first_buy_price,
    first_buy.first_buy_trader,
    first_buy.first_buy_sol
  FROM recent_buy_mints recent
  JOIN sniper.launches l
    ON l.mint = recent.mint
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
      AND t.sol_amount >= 0.001
      AND (l.creator IS NULL OR t.trader IS DISTINCT FROM l.creator)
    ORDER BY t.event_at ASC, t.id ASC
    LIMIT 1
  ) first_buy
  WHERE l.received_at >= pg_catalog.now() - interval '24 hours'
    AND l.event_at <= pg_catalog.now() + interval '5 seconds'
    AND first_buy.first_buy_at >= pg_catalog.now() - interval '15 seconds'
    AND first_buy.first_buy_received_at >= pg_catalog.now() - interval '15 seconds'
    AND first_buy.first_buy_received_at <= pg_catalog.now() + interval '5 seconds'
    AND first_buy.first_buy_at <= pg_catalog.now() + interval '5 seconds'
    AND first_buy.first_buy_received_at - first_buy.first_buy_at <= interval '5 seconds'
    AND first_buy.first_buy_sol >= 0.001
    AND (l.creator IS NULL OR first_buy.first_buy_trader IS DISTINCT FROM l.creator)
)
SELECT
  s.telegram_id,
  c.mint,
  c.first_buy_at AS launch_at,
  c.first_buy_at AS entry_at,
  c.first_buy_price AS entry_price_sol,
  c.first_buy_trader AS entry_trader,
  s.max_trade_sol,
  s.max_slippage_bps
FROM live_users s
CROSS JOIN candidate_mints c
WHERE
  (NOT s.require_socials OR EXISTS (
    SELECT 1
    FROM sniper.token_social_status ss
    WHERE ss.mint = c.mint
      AND ss.has_socials IS TRUE
  ))
  AND NOT EXISTS (
    SELECT 1
    FROM sniper.positions p
    WHERE p.telegram_id = s.telegram_id
      AND p.mint = c.mint
  )
  AND NOT EXISTS (
    SELECT 1
    FROM sniper.live_orders o
    WHERE o.telegram_id = s.telegram_id
      AND o.mint = c.mint
      AND o.side = 'buy'
      AND o.status IN ('prepared', 'broadcasting', 'submitted', 'unknown')
  )
  AND (
    (SELECT count(*)
     FROM sniper.positions p
     WHERE p.telegram_id = s.telegram_id
       AND p.status IN ('buy_pending', 'open', 'sell_pending'))
    +
    (SELECT count(*)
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
       ))
  ) < s.max_open_positions
  AND NOT (
    s.creator_policy = 'first'
    AND c.creator IS NOT NULL
    AND (
      SELECT count(*)
      FROM sniper.launches history
      WHERE history.creator = c.creator
    ) > 1
  )
  AND NOT (
    s.creator_policy = 'repeat'
    AND (
      c.creator IS NULL
      OR (
        SELECT count(*)
        FROM sniper.launches history
        WHERE history.creator = c.creator
      ) <= 1
    )
  )
ORDER BY c.first_buy_at ASC
LIMIT 100;
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_entry_candidates() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_entry_candidates() TO service_role;
