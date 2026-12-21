-- Source-aware Live candidate mux. Preserve Pump + DEX + Boost/Listing lanes;
-- Smart Money remains excluded from the primary Live mux.
-- Candidate eligibility, safety gates, route selection and lot sizing are unchanged.
CREATE OR REPLACE FUNCTION public.sniper_live_entry_candidates_mux_v2()
RETURNS TABLE(
  telegram_id bigint,
  mint text,
  launch_at timestamptz,
  entry_at timestamptz,
  entry_price_sol numeric,
  entry_trader text,
  max_trade_sol numeric,
  max_slippage_bps integer,
  execution_route text,
  source_keys text[],
  source_details jsonb
)
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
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
  -- Match the deployed Production mux exactly: Boost/Listing first, then
  -- DEX/Jupiter, then Pump. First matching lane owns the mint per user.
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
         'matched_trade_trader', t.trader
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

REVOKE ALL ON FUNCTION public.sniper_live_entry_candidates_mux_v2() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_entry_candidates_mux_v2() TO service_role;
