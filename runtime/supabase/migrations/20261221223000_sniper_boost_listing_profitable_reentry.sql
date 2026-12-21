-- Re-entry is allowed only after the latest position for this mint was
-- fully closed with positive realized net PnL. Any active position, unknown
-- result, loss, or newer BUY attempt blocks the mint before it reaches the
-- candidate queue. The profitable position id becomes the next idempotency
-- generation so the old confirmed BUY cannot mask the permitted re-entry.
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
LEFT JOIN LATERAL (
  SELECT p.id, p.status, p.net_pnl_sol, p.closed_at, p.quote_valuation_pending
  FROM sniper.positions p
  WHERE p.telegram_id = s.telegram_id AND p.mint = c.mint
  ORDER BY p.opened_at DESC, p.created_at DESC
  LIMIT 1
) last_position ON true
WHERE opt.enabled IS TRUE
  AND s.enabled IS TRUE AND s.mode = 'live' AND s.live_armed IS TRUE
  AND s.live_confirmed_at IS NOT NULL
  AND s.max_trade_sol > 0 AND s.max_trade_sol <= opt.max_lot_sol
  AND (NOT s.exclude_mayhem OR c.is_mayhem IS NOT TRUE)
  AND NOT EXISTS (
    SELECT 1 FROM sniper.positions p
    WHERE p.telegram_id=s.telegram_id AND p.mint=c.mint
      AND p.status IN ('buy_pending','open','sell_pending','parked')
  )
  AND (
    (
      -- A never-purchased mint may enter once. A failed/uncertain historical
      -- BUY with no position is not repeatedly retried from the discovery feed.
      last_position.id IS NULL
      AND NOT EXISTS (
        SELECT 1 FROM sniper.live_orders o
        WHERE o.telegram_id=s.telegram_id AND o.mint=c.mint AND o.side='buy'
      )
      AND NOT EXISTS (
        SELECT 1 FROM sniper.live_orders_archive a
        WHERE a.telegram_id=s.telegram_id AND a.mint=c.mint AND a.side='buy'
      )
    )
    OR
    (
      -- Re-entry requires the latest completed position to have positive
      -- realized net PnL after fees, with valuation fully reconciled.
      last_position.status = 'closed'
      AND last_position.closed_at IS NOT NULL
      AND last_position.net_pnl_sol > 0
      AND last_position.quote_valuation_pending IS FALSE
      -- Once a re-entry attempt has been created, do not enqueue it again.
      AND NOT EXISTS (
        SELECT 1 FROM sniper.live_orders o
        WHERE o.telegram_id=s.telegram_id AND o.mint=c.mint AND o.side='buy'
          AND o.created_at >= last_position.closed_at
      )
      AND NOT EXISTS (
        SELECT 1 FROM sniper.live_orders_archive a
        WHERE a.telegram_id=s.telegram_id AND a.mint=c.mint AND a.side='buy'
          AND a.created_at >= last_position.closed_at
      )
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

-- Preserve the existing source-aware mux and expose the profitable closed
-- position id only as an internal idempotency generation for Boost/Listing.
CREATE OR REPLACE FUNCTION public.sniper_live_entry_candidates_mux_v2()
RETURNS TABLE(
  telegram_id bigint, mint text, launch_at timestamptz, entry_at timestamptz,
  entry_price_sol numeric, entry_trader text, max_trade_sol numeric,
  max_slippage_bps integer, execution_route text, source_keys text[],
  source_details jsonb
)
LANGUAGE sql SECURITY DEFINER SET search_path TO ''
AS $function$
WITH dex AS MATERIALIZED (
  SELECT d.*,
         row_number() OVER (ORDER BY d.entry_at DESC, d.mint) AS ordinality
  FROM public.sniper_live_dex_entry_candidates() d
),
pump AS MATERIALIZED (
  SELECT p.*,
         row_number() OVER (ORDER BY p.entry_at DESC, p.mint) AS ordinality
  FROM public.sniper_live_entry_candidates() p
),
boost_listing AS MATERIALIZED (
  SELECT b.*,
         row_number() OVER (ORDER BY b.entry_at DESC, b.mint) AS ordinality
  FROM public.sniper_live_boost_listing_entry_candidates() b
),
merged AS (
  SELECT b.telegram_id,b.mint,b.launch_at,b.entry_at,b.entry_price_sol,b.entry_trader,
         b.max_trade_sol,b.max_slippage_bps,'boost_listing'::text AS execution_route,
         b.ordinality, 3 AS route_priority
  FROM boost_listing b
  UNION ALL
  SELECT d.telegram_id,d.mint,d.launch_at,d.entry_at,d.entry_price_sol,d.entry_trader,
         d.max_trade_sol,d.max_slippage_bps,'jupiter'::text AS execution_route,
         d.ordinality, 2 AS route_priority
  FROM dex d
  WHERE NOT EXISTS (
    SELECT 1 FROM boost_listing b
    WHERE b.telegram_id=d.telegram_id AND b.mint=d.mint
  )
  UNION ALL
  SELECT p.telegram_id,p.mint,p.launch_at,p.entry_at,p.entry_price_sol,p.entry_trader,
         p.max_trade_sol,p.max_slippage_bps,'pump'::text AS execution_route,
         p.ordinality, 1 AS route_priority
  FROM pump p
  WHERE NOT EXISTS (
    SELECT 1 FROM boost_listing b
    WHERE b.telegram_id=p.telegram_id AND b.mint=p.mint
  )
    AND NOT EXISTS (
      SELECT 1 FROM dex d
      WHERE d.telegram_id=p.telegram_id AND d.mint=p.mint
    )
)
SELECT m.telegram_id,m.mint,m.launch_at,m.entry_at,m.entry_price_sol,m.entry_trader,
       m.max_trade_sol,m.max_slippage_bps,m.execution_route,
       ARRAY(
         SELECT DISTINCT src.source_key
         FROM unnest(
           ARRAY_REMOVE(ARRAY[
             CASE WHEN NULLIF(t.source,'') IS NOT NULL
                        AND t.source <> 'legacy_unattributed'
                  THEN 'trade:' || t.source END,
             CASE WHEN NULLIF(l.source,'') IS NOT NULL THEN 'launch:' || l.source END
           ], NULL) || COALESCE(dc.source_keys, ARRAY[]::text[])
         ) AS src(source_key)
         WHERE src.source_key IS NOT NULL
         ORDER BY src.source_key
       ) AS source_keys,
       jsonb_build_object(
         'trade_source', t.source,
         'launch_source', l.source,
         'discovery_source_details', COALESCE(dc.source_details, '{}'::jsonb),
         'discovery_source_keys', COALESCE(to_jsonb(dc.source_keys), '[]'::jsonb),
         'matched_trade_at', t.event_at,
         'matched_trade_trader', t.trader,
         'reentry_after_position_id',
           CASE WHEN m.execution_route='boost_listing' THEN (
             SELECT p.id::text
             FROM sniper.positions p
             WHERE p.telegram_id=m.telegram_id AND p.mint=m.mint
             ORDER BY p.opened_at DESC,p.created_at DESC
             LIMIT 1
           ) ELSE NULL END
       ) AS source_details
FROM merged m
LEFT JOIN LATERAL (
  SELECT tt.source,tt.event_at,tt.trader
  FROM sniper.token_trades tt
  WHERE tt.mint=m.mint
    AND tt.side='buy'
    AND tt.event_at=m.entry_at
    AND (m.entry_trader IS NULL OR tt.trader=m.entry_trader)
  ORDER BY tt.id DESC
  LIMIT 1
) t ON true
LEFT JOIN LATERAL (
  SELECT ll.source
  FROM sniper.launches ll
  WHERE ll.mint=m.mint
    AND ll.event_at=m.launch_at
  ORDER BY ll.event_at DESC
  LIMIT 1
) l ON true
LEFT JOIN LATERAL (
  SELECT
    ARRAY(
      SELECT k.source_key
      FROM unnest(COALESCE(dcc.source_keys, ARRAY[]::text[])) AS k(source_key)
      JOIN LATERAL (
        SELECT dcc.source_details -> k.source_key AS detail
      ) raw ON true
      WHERE jsonb_typeof(raw.detail) = 'object'
        AND COALESCE(raw.detail ->> 'source_message_at', raw.detail ->> 'observed_at') IS NOT NULL
        AND COALESCE(raw.detail ->> 'source_message_at', raw.detail ->> 'observed_at')
          ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}'
        AND pg_catalog.pg_input_is_valid(
          COALESCE(raw.detail ->> 'source_message_at', raw.detail ->> 'observed_at'),
          'timestamp with time zone'
        )
        AND (COALESCE(raw.detail ->> 'source_message_at', raw.detail ->> 'observed_at'))::timestamptz
            <= m.entry_at
      ORDER BY k.source_key
    ) AS source_keys,
    COALESCE((
      SELECT jsonb_object_agg(k.source_key, dcc.source_details -> k.source_key)
      FROM unnest(COALESCE(dcc.source_keys, ARRAY[]::text[])) AS k(source_key)
      JOIN LATERAL (
        SELECT dcc.source_details -> k.source_key AS detail
      ) raw ON true
      WHERE jsonb_typeof(raw.detail) = 'object'
        AND COALESCE(raw.detail ->> 'source_message_at', raw.detail ->> 'observed_at') IS NOT NULL
        AND COALESCE(raw.detail ->> 'source_message_at', raw.detail ->> 'observed_at')
          ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}'
        AND pg_catalog.pg_input_is_valid(
          COALESCE(raw.detail ->> 'source_message_at', raw.detail ->> 'observed_at'),
          'timestamp with time zone'
        )
        AND (COALESCE(raw.detail ->> 'source_message_at', raw.detail ->> 'observed_at'))::timestamptz
            <= m.entry_at
    ), '{}'::jsonb) AS source_details
  FROM public.sniper_discovery_candidates dcc
  WHERE dcc.mint=m.mint
  ORDER BY dcc.last_seen_at DESC
  LIMIT 1
) dc ON true
ORDER BY m.route_priority DESC,m.ordinality,m.mint
LIMIT 100;
$function$;

NOTIFY pgrst, 'reload schema';
