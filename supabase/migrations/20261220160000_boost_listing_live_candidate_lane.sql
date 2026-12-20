-- Boost / Listing gets an isolated Jupiter entry lane.
-- Fail closed: no settings row means this lane is disabled for that user.
CREATE TABLE IF NOT EXISTS sniper.boost_listing_live_settings (
  telegram_id bigint PRIMARY KEY REFERENCES sniper.user_settings(telegram_id) ON DELETE CASCADE,
  enabled boolean NOT NULL DEFAULT false,
  max_lot_sol numeric NOT NULL DEFAULT 0.002 CHECK (max_lot_sol > 0 AND max_lot_sol <= 0.02),
  updated_at timestamptz NOT NULL DEFAULT now()
);

-- Keep the per-user switch private like the other sniper control tables.
ALTER TABLE sniper.boost_listing_live_settings ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE sniper.boost_listing_live_settings FROM PUBLIC, anon, authenticated;
GRANT ALL ON TABLE sniper.boost_listing_live_settings TO service_role;

CREATE OR REPLACE FUNCTION public.sniper_live_boost_listing_entry_candidates()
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
WITH source_candidates AS MATERIALIZED (
  SELECT c.mint, c.first_seen_at, c.last_seen_at, c.source_keys,
         l.event_at AS launch_event, l.is_mayhem
  FROM public.sniper_discovery_candidates c
  JOIN sniper.launches l ON l.mint = c.mint
  WHERE c.last_seen_at BETWEEN pg_catalog.now() - interval '180 seconds'
                           AND pg_catalog.now() + interval '5 seconds'
    AND EXISTS (
      SELECT 1
      FROM pg_catalog.unnest(c.source_keys) AS sk(source_key)
      WHERE (
        sk.source_key = ANY (ARRAY[
          'dex_latest_boost',
          'dex_top_boost',
          'dex_latest_ads',
          'geckoterminal_new_pools'
        ]::text[])
        OR sk.source_key LIKE 'telegram:%'
      )
      AND CASE
        WHEN pg_catalog.pg_input_is_valid(
          NULLIF(c.source_details -> sk.source_key ->> 'observed_at', ''),
          'timestamptz'
        )
        THEN (c.source_details -> sk.source_key ->> 'observed_at')::timestamptz
             BETWEEN pg_catalog.now() - interval '180 seconds'
                 AND pg_catalog.now() + interval '5 seconds'
        ELSE false
      END
    )
),
fresh_buy AS MATERIALIZED (
  SELECT DISTINCT ON (t.mint)
         t.mint, t.event_at, t.price_sol, t.trader
  FROM sniper.token_trades t
  WHERE t.side = 'buy'
    AND t.trader IS NOT NULL
    AND t.price_sol > 0
    AND t.sol_amount > 0
    AND t.token_amount > 0
    AND t.event_at BETWEEN pg_catalog.now() - interval '15 seconds'
                       AND pg_catalog.now() + interval '5 seconds'
    AND t.received_at BETWEEN pg_catalog.now() - interval '15 seconds'
                          AND pg_catalog.now() + interval '5 seconds'
    AND t.received_at - t.event_at BETWEEN interval '-2 seconds' AND interval '20 seconds'
  ORDER BY t.mint, t.event_at DESC, t.id DESC
)
SELECT s.telegram_id,
       c.mint,
       coalesce(c.launch_event, c.first_seen_at),
       b.event_at,
       b.price_sol,
       b.trader,
       s.max_trade_sol,
       s.max_slippage_bps
FROM sniper.boost_listing_live_settings opt
JOIN sniper.user_settings s ON s.telegram_id = opt.telegram_id
JOIN sniper.wallets w ON w.telegram_id = s.telegram_id
  AND w.status = 'active'
  AND w.custody_mode = 'managed'
  AND w.vault_secret_id IS NOT NULL
CROSS JOIN source_candidates c
JOIN fresh_buy b ON b.mint = c.mint
WHERE opt.enabled IS TRUE
  AND s.enabled IS TRUE
  AND s.mode = 'live'
  AND s.live_armed IS TRUE
  AND s.live_confirmed_at IS NOT NULL
  AND s.max_trade_sol > 0
  AND s.max_trade_sol <= opt.max_lot_sol
  AND (NOT s.exclude_mayhem OR c.is_mayhem IS NOT TRUE)
  AND NOT EXISTS (
    SELECT 1 FROM sniper.positions p
    WHERE p.telegram_id = s.telegram_id AND p.mint = c.mint
      AND p.status IN ('buy_pending', 'open', 'sell_pending', 'parked')
  )
  AND NOT EXISTS (
    SELECT 1 FROM sniper.live_orders o
    WHERE o.telegram_id = s.telegram_id AND o.mint = c.mint AND o.side = 'buy'
      AND (
        o.status IN ('prepared', 'broadcasting', 'submitted', 'unknown')
        OR (o.status = 'confirmed' AND NOT EXISTS (
          SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id = o.id
        ))
      )
  )
  AND (
    SELECT count(*) FROM sniper.positions p
    WHERE p.telegram_id = s.telegram_id
      AND p.status IN ('buy_pending', 'open', 'sell_pending')
  ) + (
    SELECT count(*) FROM sniper.live_orders o
    WHERE o.telegram_id = s.telegram_id AND o.side = 'buy'
      AND (
        o.status IN ('prepared', 'broadcasting', 'submitted', 'unknown')
        OR (o.status = 'confirmed' AND NOT EXISTS (
          SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id = o.id
        ))
      )
  ) < s.max_open_positions
ORDER BY b.event_at DESC, c.last_seen_at DESC, c.mint
LIMIT 50;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_live_entry_candidates_mux()
RETURNS TABLE(
  telegram_id bigint,
  mint text,
  launch_at timestamptz,
  entry_at timestamptz,
  entry_price_sol numeric,
  entry_trader text,
  max_trade_sol numeric,
  max_slippage_bps integer,
  execution_route text
)
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $function$
WITH dex AS MATERIALIZED (
  SELECT * FROM public.sniper_live_dex_entry_candidates() WITH ORDINALITY
),
pump AS MATERIALIZED (
  SELECT * FROM public.sniper_live_entry_candidates() WITH ORDINALITY
),
smart_money AS MATERIALIZED (
  SELECT * FROM public.sniper_live_smart_money_entry_candidates() WITH ORDINALITY
),
boost_listing AS MATERIALIZED (
  SELECT * FROM public.sniper_live_boost_listing_entry_candidates() WITH ORDINALITY
),
merged AS (
  SELECT p.telegram_id,p.mint,p.launch_at,p.entry_at,p.entry_price_sol,p.entry_trader,
         p.max_trade_sol,p.max_slippage_bps,'pump'::text execution_route,p.ordinality
  FROM pump p
  WHERE NOT EXISTS (SELECT 1 FROM dex d WHERE d.telegram_id=p.telegram_id AND d.mint=p.mint)
    AND NOT EXISTS (SELECT 1 FROM smart_money sm WHERE sm.telegram_id=p.telegram_id AND sm.mint=p.mint)
    AND NOT EXISTS (SELECT 1 FROM boost_listing bl WHERE bl.telegram_id=p.telegram_id AND bl.mint=p.mint)
  UNION ALL
  SELECT sm.telegram_id,sm.mint,sm.launch_at,sm.entry_at,sm.entry_price_sol,sm.entry_trader,
         sm.max_trade_sol,sm.max_slippage_bps,'jupiter'::text,sm.ordinality
  FROM smart_money sm
  WHERE NOT EXISTS (SELECT 1 FROM pump p WHERE p.telegram_id=sm.telegram_id AND p.mint=sm.mint)
    AND NOT EXISTS (SELECT 1 FROM boost_listing bl WHERE bl.telegram_id=sm.telegram_id AND bl.mint=sm.mint)
  UNION ALL
  SELECT d.telegram_id,d.mint,d.launch_at,d.entry_at,d.entry_price_sol,d.entry_trader,
         d.max_trade_sol,d.max_slippage_bps,'jupiter'::text,d.ordinality
  FROM dex d
  WHERE NOT EXISTS (SELECT 1 FROM pump p WHERE p.telegram_id=d.telegram_id AND p.mint=d.mint)
    AND NOT EXISTS (SELECT 1 FROM smart_money sm WHERE sm.telegram_id=d.telegram_id AND sm.mint=d.mint)
    AND NOT EXISTS (SELECT 1 FROM boost_listing bl WHERE bl.telegram_id=d.telegram_id AND bl.mint=d.mint)
  UNION ALL
  SELECT bl.telegram_id,bl.mint,bl.launch_at,bl.entry_at,bl.entry_price_sol,bl.entry_trader,
         bl.max_trade_sol,bl.max_slippage_bps,'jupiter'::text,bl.ordinality
  FROM boost_listing bl
  WHERE NOT EXISTS (SELECT 1 FROM pump p WHERE p.telegram_id=bl.telegram_id AND p.mint=bl.mint)
    AND NOT EXISTS (SELECT 1 FROM smart_money sm WHERE sm.telegram_id=bl.telegram_id AND sm.mint=bl.mint)
    AND NOT EXISTS (SELECT 1 FROM dex d WHERE d.telegram_id=bl.telegram_id AND d.mint=bl.mint)
)
SELECT m.telegram_id,m.mint,m.launch_at,m.entry_at,m.entry_price_sol,m.entry_trader,
       m.max_trade_sol,m.max_slippage_bps,m.execution_route
FROM merged m
ORDER BY m.ordinality,m.execution_route DESC
LIMIT 100;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_live_dex_entry_allowed_v2(
  p_telegram_id bigint,
  p_mint text,
  p_amount numeric
)
RETURNS boolean
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $function$
SELECT
  EXISTS (
    SELECT 1
    FROM public.sniper_live_dex_entry_candidates() d
    WHERE d.telegram_id = p_telegram_id
      AND d.mint = p_mint
      AND d.max_trade_sol = p_amount
  )
  OR EXISTS (
    SELECT 1
    FROM public.sniper_live_boost_listing_entry_candidates() b
    WHERE b.telegram_id = p_telegram_id
      AND b.mint = p_mint
      AND b.max_trade_sol = p_amount
  );
$function$;


-- Match the existing Live RPC permission model: service_role only.
REVOKE ALL ON FUNCTION public.sniper_live_boost_listing_entry_candidates() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.sniper_live_boost_listing_entry_candidates() TO service_role;
