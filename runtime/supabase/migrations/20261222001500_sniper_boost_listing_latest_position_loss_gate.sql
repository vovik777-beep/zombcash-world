-- Re-entry policy for Boost / Listing:
-- * Block mints with an active/parked position.
-- * Block re-entry for five minutes after the latest completed position realized a net loss.
-- * Allow re-entry after the latest completed position is non-loss.
-- Keep same-mint in-flight BUY protection; historical terminal orders alone
-- must not permanently suppress profitable mints or keep them in the queue.
CREATE OR REPLACE FUNCTION public.sniper_live_boost_listing_entry_candidates()
RETURNS TABLE(
  telegram_id bigint, mint text, launch_at timestamptz, entry_at timestamptz,
  entry_price_sol numeric, entry_trader text, max_trade_sol numeric,
  max_slippage_bps integer
)
LANGUAGE sql SECURITY DEFINER SET search_path TO ''
AS $function$
WITH source_candidates AS MATERIALIZED (
  SELECT c.mint, c.first_seen_at, c.last_seen_at, c.source_keys,
         l.event_at AS launch_event, l.is_mayhem
  FROM public.sniper_discovery_candidates c
  LEFT JOIN sniper.launches l ON l.mint = c.mint
  WHERE c.last_seen_at BETWEEN pg_catalog.now() - interval '180 seconds'
                           AND pg_catalog.now() + interval '5 seconds'
    AND EXISTS (
      SELECT 1
      FROM pg_catalog.unnest(c.source_keys) AS sk(source_key)
      WHERE (
        sk.source_key = ANY (ARRAY[
          'dex_latest_boost','dex_top_boost','dex_latest_ads',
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
)
SELECT s.telegram_id, c.mint,
       coalesce(c.launch_event, c.first_seen_at),
       c.last_seen_at,
       NULL::numeric,
       NULL::text,
       s.max_trade_sol,
       s.max_slippage_bps
FROM sniper.boost_listing_live_settings opt
JOIN sniper.user_settings s ON s.telegram_id = opt.telegram_id
JOIN sniper.wallets w ON w.telegram_id = s.telegram_id
  AND w.status = 'active' AND w.custody_mode = 'managed'
  AND w.vault_secret_id IS NOT NULL
CROSS JOIN source_candidates c
WHERE opt.enabled IS TRUE
  AND s.enabled IS TRUE AND s.mode = 'live' AND s.live_armed IS TRUE
  AND s.live_confirmed_at IS NOT NULL
  AND s.max_trade_sol > 0 AND s.max_trade_sol <= opt.max_lot_sol
  AND (NOT s.exclude_mayhem OR c.is_mayhem IS NOT TRUE)
  -- Any unresolved position blocks the mint.
  AND NOT EXISTS (
    SELECT 1 FROM sniper.positions p
    WHERE p.telegram_id=s.telegram_id AND p.mint=c.mint
      AND p.status IN ('buy_pending','open','sell_pending','parked')
  )
  -- Only the latest position outcome controls the loss block. A latest loss
  -- blocks re-entry for five minutes from close; after that, re-entry is allowed.
  AND NOT EXISTS (
    SELECT 1 FROM sniper.positions p
    WHERE p.telegram_id=s.telegram_id AND p.mint=c.mint
      AND p.status='closed' AND p.net_pnl_sol < 0
      AND coalesce(p.closed_at,p.updated_at,p.opened_at,p.created_at)
          >= pg_catalog.now() - interval '5 minutes'
      AND NOT EXISTS (
        SELECT 1 FROM sniper.positions newer
        WHERE newer.telegram_id=p.telegram_id AND newer.mint=p.mint
          AND (
            coalesce(newer.closed_at,newer.updated_at,newer.opened_at,newer.created_at),
            newer.id
          ) > (
            coalesce(p.closed_at,p.updated_at,p.opened_at,p.created_at),
            p.id
          )
      )
  )
  -- Keep protection for a BUY that has not reached a reconciled terminal fill.
  AND NOT EXISTS (
    SELECT 1 FROM sniper.live_orders o
    WHERE o.telegram_id=s.telegram_id AND o.mint=c.mint AND o.side='buy'
      AND (
        o.status IN ('prepared','broadcasting','submitted','unknown')
        OR (o.status='confirmed' AND NOT EXISTS (
          SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id
        ))
      )
  )
  AND (
    SELECT count(*) FROM sniper.positions p
    WHERE p.telegram_id=s.telegram_id
      AND p.status IN ('buy_pending','open','sell_pending')
  ) + (
    SELECT count(*) FROM sniper.live_orders o
    WHERE o.telegram_id=s.telegram_id AND o.side='buy'
      AND (
        o.status IN ('prepared','broadcasting','submitted','unknown')
        OR (o.status='confirmed' AND NOT EXISTS (
          SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id
        ))
      )
  ) < s.max_open_positions
ORDER BY c.last_seen_at DESC, c.mint
LIMIT 50;
$function$;

NOTIFY pgrst, 'reload schema';
