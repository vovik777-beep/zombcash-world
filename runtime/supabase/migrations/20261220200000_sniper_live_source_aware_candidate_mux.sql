-- Additive, source-aware version of the Live candidate mux.
-- Mirrors the current Pump + DEX lanes only; Smart Money remains excluded.
-- No entry eligibility, freshness, ordering, route, or lot policy is changed.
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
  SELECT * FROM public.sniper_live_dex_entry_candidates() WITH ORDINALITY
),
pump AS MATERIALIZED (
  SELECT * FROM public.sniper_live_entry_candidates() WITH ORDINALITY
),
merged AS (
  SELECT p.telegram_id,p.mint,p.launch_at,p.entry_at,p.entry_price_sol,p.entry_trader,
         p.max_trade_sol,p.max_slippage_bps,'pump'::text AS execution_route,p.ordinality
  FROM pump p
  WHERE NOT EXISTS (SELECT 1 FROM dex d WHERE d.telegram_id=p.telegram_id AND d.mint=p.mint)
  UNION ALL
  SELECT d.telegram_id,d.mint,d.launch_at,d.entry_at,d.entry_price_sol,d.entry_trader,
         d.max_trade_sol,d.max_slippage_bps,'jupiter'::text,d.ordinality
  FROM dex d
  WHERE NOT EXISTS (SELECT 1 FROM pump p WHERE p.telegram_id=d.telegram_id AND p.mint=d.mint)
)
SELECT m.telegram_id,m.mint,m.launch_at,m.entry_at,m.entry_price_sol,m.entry_trader,
       m.max_trade_sol,m.max_slippage_bps,m.execution_route,
       ARRAY(
         SELECT DISTINCT src.source_key
         FROM unnest(
           ARRAY_REMOVE(ARRAY[
             CASE WHEN NULLIF(t.source,'') IS NOT NULL THEN 'trade:' || t.source END,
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
LEFT JOIN sniper.launches l ON l.mint=m.mint
LEFT JOIN public.sniper_discovery_candidates dc ON dc.mint=m.mint
ORDER BY m.ordinality,m.execution_route DESC
LIMIT 100;
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_entry_candidates_mux_v2() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_entry_candidates_mux_v2() TO service_role;
