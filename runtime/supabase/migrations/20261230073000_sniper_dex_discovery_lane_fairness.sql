-- Reserve bounded DEX discovery capacity for each independent source lane.
-- Prevent the larger 5m Trending feed from starving the profile-flow feed.
BEGIN;
SET LOCAL lock_timeout='3s';
SET LOCAL statement_timeout='30s';
CREATE OR REPLACE FUNCTION sniper.dex_discovery_market_candidates()
 RETURNS TABLE(mint text, pair_address text, dex_id text, quote_mint text, liquidity_usd numeric, volume_h1_usd numeric, buys_m5 integer, sells_m5 integer, change_m5_pct numeric, observed_at timestamp with time zone, market_cap_usd numeric, source_key text)
 LANGUAGE sql
 STABLE
 SET search_path TO ''
AS $function$
WITH base AS MATERIALIZED (
 SELECT c.mint,c.pair_address,c.dex_id,c.quote_mint,c.liquidity_usd,c.volume_h1_usd,
        c.buys_m5,c.sells_m5,c.change_m5_pct,
        least(c.last_seen_at,c.liquidity_observed_at) AS observed_at,c.market_cap_usd,k.source_key,
        CASE WHEN k.source_key IN ('dexscreener_trending_5m','geckoterminal_trending_5m') THEN 'trending_5m'
             WHEN k.source_key='dexscreener_profiles_flow' THEN 'flow_only'
             ELSE 'legacy' END AS source_lane,
        CASE WHEN pg_catalog.pg_input_is_valid(c.source_details->k.source_key->>'rank','integer')
             THEN (c.source_details->k.source_key->>'rank')::integer ELSE 999999 END AS source_rank,
        c.last_seen_at
 FROM public.sniper_discovery_candidates c
 JOIN public.sniper_smart_money_source_settings cfg ON cfg.singleton IS TRUE
 CROSS JOIN LATERAL (
   SELECT sk AS source_key FROM pg_catalog.unnest(c.source_keys) sk
   WHERE sk IN ('dexscreener_active','geckoterminal_new_pools','dexscreener_trending_5m','geckoterminal_trending_5m','dexscreener_profiles_flow')
     AND cfg.discovery_sources #>> '{dex_selection,enabled}'='true'
     AND cfg.discovery_sources #>> ARRAY['dex_selection','sources',sk]='true'
     AND (sk IN ('dexscreener_trending_5m','geckoterminal_trending_5m','dexscreener_profiles_flow') OR CASE WHEN pg_catalog.pg_input_is_valid(COALESCE(c.source_details->sk->>'last_observed_at',c.source_details->sk->>'observed_at'),'timestamptz')
         THEN (COALESCE(c.source_details->sk->>'last_observed_at',c.source_details->sk->>'observed_at'))::timestamptz
           BETWEEN pg_catalog.now()-interval '180 seconds' AND pg_catalog.now()+interval '5 seconds'
         ELSE false END)
   ORDER BY CASE WHEN sk IN ('dexscreener_trending_5m','geckoterminal_trending_5m') THEN 0 WHEN sk='dexscreener_profiles_flow' THEN 1 ELSE 2 END, sk LIMIT 1
 ) k
 WHERE c.pair_address ~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'
   AND c.dex_id IN ('raydium','orca','meteora','pumpswap','pump-amm')
   AND c.quote_mint IN ('So11111111111111111111111111111111111111112','EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v')
   AND (
     k.source_key IN ('dexscreener_trending_5m','geckoterminal_trending_5m','dexscreener_profiles_flow')
     OR (
       c.liquidity_usd>=1500 AND c.volume_h1_usd>=750
       AND c.market_observed_fields @> ARRAY['volume_h1_usd','buys_m5','sells_m5','change_m5_pct']::text[]
       AND c.buys_m5>=1 AND c.sells_m5>=0 AND c.buys_m5>=c.sells_m5
       AND c.change_m5_pct BETWEEN 0.1 AND 100
       AND c.last_seen_at BETWEEN pg_catalog.now()-interval '180 seconds' AND pg_catalog.now()+interval '5 seconds'
       AND c.liquidity_observed_at BETWEEN pg_catalog.now()-interval '180 seconds' AND pg_catalog.now()+interval '5 seconds'
     )
   )
), ranked AS (
 SELECT b.*,
        row_number() OVER (PARTITION BY b.source_lane
          ORDER BY b.source_rank,b.last_seen_at DESC,b.volume_h1_usd DESC,b.mint) AS lane_rank
 FROM base b
)
SELECT mint,pair_address,dex_id,quote_mint,liquidity_usd,volume_h1_usd,
       buys_m5,sells_m5,change_m5_pct,observed_at,market_cap_usd,source_key
FROM ranked
WHERE (source_lane='trending_5m' AND lane_rank<=25)
   OR (source_lane='flow_only' AND lane_rank<=15)
   OR (source_lane='legacy' AND lane_rank<=10)
ORDER BY CASE source_lane WHEN 'trending_5m' THEN 0 WHEN 'flow_only' THEN 1 ELSE 2 END,
         lane_rank,mint
LIMIT 50;
$function$;
COMMIT;