-- Flow-only DEXScreener profile lane. Reuses existing latest/recent profile requests; no extra provider calls.
BEGIN;
SET LOCAL lock_timeout='3s';
SET LOCAL statement_timeout='30s';
UPDATE public.sniper_smart_money_source_settings
SET discovery_sources=jsonb_set(coalesce(discovery_sources,'{}'::jsonb),'{dex_selection,sources,dexscreener_profiles_flow}','true'::jsonb,true),updated_at=pg_catalog.now()
WHERE singleton IS TRUE;
CREATE OR REPLACE FUNCTION sniper.dex_discovery_market_candidates()
 RETURNS TABLE(mint text, pair_address text, dex_id text, quote_mint text, liquidity_usd numeric, volume_h1_usd numeric, buys_m5 integer, sells_m5 integer, change_m5_pct numeric, observed_at timestamp with time zone, market_cap_usd numeric, source_key text)
 LANGUAGE sql
 STABLE
 SET search_path TO ''
AS $function$
 SELECT c.mint,c.pair_address,c.dex_id,c.quote_mint,c.liquidity_usd,c.volume_h1_usd,
        c.buys_m5,c.sells_m5,c.change_m5_pct,
        least(c.last_seen_at,c.liquidity_observed_at) AS observed_at,c.market_cap_usd,k.source_key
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
 ORDER BY CASE WHEN k.source_key IN ('dexscreener_trending_5m','geckoterminal_trending_5m') THEN 0 WHEN k.source_key='dexscreener_profiles_flow' THEN 1 ELSE 2 END,
   CASE WHEN pg_catalog.pg_input_is_valid(c.source_details->k.source_key->>'rank','integer')
     THEN (c.source_details->k.source_key->>'rank')::integer ELSE 999999 END,
   c.last_seen_at DESC,c.volume_h1_usd DESC,c.mint
 LIMIT 50;
$function$;

CREATE OR REPLACE FUNCTION sniper.mux_dex_candidates(p_capacity_users bigint[])
 RETURNS TABLE(telegram_id bigint, mint text, launch_at timestamp with time zone, entry_at timestamp with time zone, entry_price_sol numeric, entry_trader text, max_trade_sol numeric, max_slippage_bps integer)
 LANGUAGE sql
 SET search_path TO ''
AS $function$
WITH active_signals AS MATERIALIZED (
  SELECT d.*, CASE WHEN l.source='dexscreener' THEN 'trending'::text ELSE 'dex'::text END AS signal_lane, l.creator, l.event_at AS launch_event, l.is_mayhem
  FROM sniper.dex_signal_observations d
  LEFT JOIN sniper.launches l ON l.mint=d.mint
  WHERE d.observed_at BETWEEN pg_catalog.now()-interval '45 seconds' AND pg_catalog.now()
    AND d.liquidity_usd >= 1500
    AND d.volume_h1_usd >= 750
    AND coalesce(d.buys_m5,0) >= 1
    AND coalesce(d.buys_m5,0) >= coalesce(d.sells_m5,0)
    AND d.change_m5_pct BETWEEN 0.1 AND 20
    AND NOT EXISTS (SELECT 1 FROM sniper.dex_discovery_market_candidates() t
      WHERE t.mint=d.mint AND t.source_key IN ('dexscreener_trending_5m','geckoterminal_trending_5m','dexscreener_profiles_flow'))
), discovery_signals AS MATERIALIZED (
  SELECT c.mint,c.pair_address,c.dex_id,c.quote_mint,c.liquidity_usd,c.volume_h1_usd,
         c.buys_m5,c.sells_m5,c.change_m5_pct,c.observed_at,c.market_cap_usd,
         CASE WHEN c.source_key='dexscreener_profiles_flow' THEN 'flow_only'::text WHEN c.source_key IN ('dexscreener_trending_5m','geckoterminal_trending_5m') THEN 'trending_5m'::text ELSE 'discovery'::text END AS signal_lane,l.creator,l.event_at AS launch_event,l.is_mayhem
  FROM sniper.dex_discovery_market_candidates() c
  LEFT JOIN sniper.launches l ON l.mint=c.mint
  WHERE NOT EXISTS (SELECT 1 FROM active_signals a WHERE a.mint=c.mint)
    AND c.source_key IN ('dexscreener_trending_5m','geckoterminal_trending_5m','dexscreener_profiles_flow','dexscreener_active','geckoterminal_new_pools')
),
market AS MATERIALIZED (
  SELECT d.*, f.*,
    (SELECT t.market_cap_sol*sp.price_usd
       FROM sniper.token_trades t
       CROSS JOIN LATERAL (
         SELECT price_usd FROM sniper.sol_usd_price
         WHERE price_usd>0 ORDER BY updated_at DESC LIMIT 1
       ) sp
      WHERE t.mint=d.mint
        AND t.market_cap_sol>0
        AND t.event_at BETWEEN pg_catalog.now()-interval '30 seconds' AND pg_catalog.now()
      ORDER BY t.event_at DESC,t.id DESC LIMIT 1
    ) AS trade_market_cap_usd
  FROM (SELECT * FROM active_signals UNION ALL SELECT * FROM discovery_signals) d
  CROSS JOIN LATERAL (
    SELECT
      count(DISTINCT t.trader) FILTER (WHERE t.side='buy' AND t.trader IS DISTINCT FROM d.creator AND t.sol_amount>=0.001) AS buyers,
      count(*) FILTER (WHERE t.side='buy' AND t.trader IS DISTINCT FROM d.creator) AS buys,
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side='buy' AND t.trader IS DISTINCT FROM d.creator),0) AS buy_sol,
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side='sell'),0) AS sell_sol,
      coalesce(max(t.wallet_buy),0) AS top_buy,
      (array_agg(t.event_at ORDER BY t.event_at DESC,t.id DESC) FILTER (WHERE t.side='buy' AND t.trader IS DISTINCT FROM d.creator))[1] AS last_at,
            (array_agg(t.trader ORDER BY t.event_at DESC,t.id DESC) FILTER (WHERE t.side='buy' AND t.trader IS DISTINCT FROM d.creator))[1] AS last_trader,
      (array_agg(t.price_sol ORDER BY t.event_at DESC,t.id DESC) FILTER (WHERE t.side='buy' AND t.trader IS DISTINCT FROM d.creator))[1] AS last_price,
      min(t.event_at) FILTER (WHERE t.side='buy' AND t.trader IS DISTINCT FROM d.creator) AS first_buy_at,
      (array_agg(t.price_sol ORDER BY t.event_at,t.id) FILTER (WHERE t.side='buy' AND t.trader IS DISTINCT FROM d.creator))[1] AS initial_buy_price
    FROM (
      SELECT t.*,
        sum(t.sol_amount) FILTER (WHERE t.side='buy' AND t.trader IS DISTINCT FROM d.creator) OVER (PARTITION BY t.trader) AS wallet_buy
      FROM sniper.token_trades t
      WHERE t.mint=d.mint
        AND t.event_at BETWEEN pg_catalog.now()-interval '30 seconds' AND pg_catalog.now()
        AND t.received_at BETWEEN pg_catalog.now()-interval '35 seconds' AND pg_catalog.now()
        AND t.received_at-t.event_at BETWEEN interval '-2 seconds' AND interval '20 seconds'
        AND t.price_sol>0 AND t.sol_amount>0 AND t.token_amount>0 AND t.trader IS NOT NULL
    ) t
  ) f
  WHERE f.buyers>=2
    AND f.buy_sol>=greatest(0.01::numeric,1.25*f.sell_sol)
    AND f.top_buy<=0.70*f.buy_sol
    AND f.last_trader IS DISTINCT FROM d.creator
    AND f.last_at>=pg_catalog.now()-interval '5 seconds'
    AND (d.signal_lane IN ('trending_5m','flow_only') OR (f.initial_buy_price>0 AND f.last_price BETWEEN f.initial_buy_price*1.002 AND f.initial_buy_price*3.00))
    AND (d.signal_lane <> 'trending' OR (
      f.buy_sol >= 1.25*f.sell_sol
      AND f.last_price BETWEEN f.initial_buy_price*1.002 AND f.initial_buy_price*3.00
    ))
)
SELECT s.telegram_id,d.mint,coalesce(c.closed_at,d.launch_event,d.observed_at),
       d.last_at,d.last_price,d.last_trader,s.max_trade_sol,s.max_slippage_bps
FROM sniper.dex_live_settings opt
JOIN sniper.user_settings s ON s.telegram_id=opt.telegram_id
JOIN sniper.wallets w ON w.telegram_id=s.telegram_id
  AND w.status='active' AND w.custody_mode='managed' AND w.vault_secret_id IS NOT NULL
CROSS JOIN market d
LEFT JOIN LATERAL (
  SELECT max(p.closed_at) AS closed_at
  FROM sniper.positions p
  WHERE p.telegram_id=s.telegram_id AND p.mint=d.mint AND p.status='closed'
) c ON true
WHERE opt.enabled AND s.enabled AND s.live_armed AND s.mode='live'
  AND s.live_confirmed_at IS NOT NULL
  AND s.max_trade_sol>0 AND s.max_trade_sol<=opt.max_lot_sol
  AND d.buyers>=greatest(1,coalesce(s.min_buy_count,1))
  AND (NOT s.exclude_mayhem OR d.is_mayhem IS NOT TRUE)
  AND (NOT s.require_socials OR EXISTS (
    SELECT 1 FROM sniper.token_social_status ss WHERE ss.mint=d.mint AND ss.has_socials IS TRUE
  ))
  AND NOT (s.creator_policy='first' AND (
    d.creator IS NULL OR (SELECT count(*) FROM sniper.launches h WHERE h.creator=d.creator)>1
  ))
  AND NOT (s.creator_policy='repeat' AND (
    d.creator IS NULL OR (SELECT count(*) FROM sniper.launches h WHERE h.creator=d.creator)<=1
  ))
  AND (c.closed_at IS NULL OR (opt.allow_reentry AND d.first_buy_at>c.closed_at))
  AND public.sniper_repeat_buy_allowed(s.telegram_id,d.mint)
  AND NOT EXISTS (
    SELECT 1 FROM (
      SELECT p.net_pnl_sol,p.closed_at FROM sniper.positions p
      WHERE p.telegram_id=s.telegram_id AND p.mint=d.mint AND p.status='closed' AND p.closed_at IS NOT NULL
      ORDER BY p.closed_at DESC,p.id DESC LIMIT 2
    ) recent
    HAVING count(*)=2 AND bool_and(coalesce(recent.net_pnl_sol,0)<0)
      AND max(recent.closed_at)>pg_catalog.now()-interval '5 minutes'
  )
  AND NOT EXISTS (
    SELECT 1 FROM sniper.positions p
    WHERE p.telegram_id=s.telegram_id AND p.mint=d.mint
      AND p.status IN ('buy_pending','open','sell_pending','parked')
  )
  AND NOT EXISTS (
    SELECT 1 FROM sniper.live_orders o
    WHERE o.telegram_id=s.telegram_id AND o.mint=d.mint AND o.side='buy'
      AND (o.status IN ('prepared','broadcasting','submitted','unknown')
        OR (o.status='confirmed' AND NOT EXISTS (
          SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id
        )))
  )
  AND NOT sniper.buy_has_ambiguous_failure(s.telegram_id,d.mint)
  AND sniper.dex_cycle_can_prepare(s.telegram_id,d.mint,coalesce(c.closed_at,'epoch'::timestamptz))
  AND CASE WHEN p_capacity_users IS NULL THEN ((
    (SELECT count(*) FROM sniper.positions p
     WHERE p.telegram_id=s.telegram_id AND p.status IN ('buy_pending','open','sell_pending'))
    +
    (SELECT count(*) FROM sniper.live_orders o
     WHERE o.telegram_id=s.telegram_id AND o.side='buy'
       AND (o.status IN ('prepared','broadcasting','submitted','unknown')
         OR (o.status='confirmed' AND NOT EXISTS (
           SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id
         ))))
  )<sniper.live_effective_open_limit(s.telegram_id,s.max_open_positions)) ELSE s.telegram_id=ANY(p_capacity_users) END
ORDER BY (d.signal_lane IN ('trending_5m','flow_only')) DESC,
         d.buy_sol-d.sell_sol DESC,d.buyers DESC,d.last_at DESC,d.mint
LIMIT 50;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_live_dex_discovery_watch_targets()
 RETURNS TABLE(mint text, source_key text)
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
 WITH admissible AS MATERIALIZED (
   SELECT s.telegram_id
   FROM sniper.dex_live_settings opt JOIN sniper.user_settings s USING(telegram_id)
   WHERE opt.enabled AND s.enabled AND s.mode='live' AND s.live_armed
     AND s.live_confirmed_at IS NOT NULL AND s.max_trade_sol>0 AND s.max_trade_sol<=opt.max_lot_sol
     AND EXISTS (SELECT 1 FROM sniper.wallets w WHERE w.telegram_id=s.telegram_id
       AND w.status='active' AND w.custody_mode='managed' AND w.vault_secret_id IS NOT NULL)
     AND (SELECT count(*) FROM sniper.positions p WHERE p.telegram_id=s.telegram_id AND p.status IN ('buy_pending','open','sell_pending'))
       + (SELECT count(*) FROM sniper.live_orders o WHERE o.telegram_id=s.telegram_id AND o.side='buy'
          AND (o.status IN ('prepared','broadcasting','submitted','unknown')
            OR (o.status='confirmed' AND NOT EXISTS(SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id))))
       < sniper.live_effective_open_limit(s.telegram_id,s.max_open_positions)
 )
 SELECT d.mint,d.source_key FROM sniper.dex_discovery_market_candidates() d
 WHERE EXISTS (SELECT 1 FROM admissible a
   WHERE NOT sniper.buy_has_ambiguous_failure(a.telegram_id,d.mint)
     AND sniper.dex_cycle_can_prepare(a.telegram_id,d.mint,coalesce(
       (SELECT max(p.closed_at) FROM sniper.positions p
        WHERE p.telegram_id=a.telegram_id AND p.mint=d.mint AND p.status='closed'),
       'epoch'::timestamptz))
     AND NOT EXISTS (
     SELECT 1 FROM sniper.positions p WHERE p.telegram_id=a.telegram_id AND p.mint=d.mint
       AND p.status IN ('buy_pending','open','sell_pending','parked'))
   AND NOT EXISTS (SELECT 1 FROM sniper.live_orders o WHERE o.telegram_id=a.telegram_id AND o.mint=d.mint
     AND o.side='buy' AND (o.status IN ('prepared','broadcasting','submitted','unknown')
       OR (o.status='confirmed' AND NOT EXISTS(SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id)))))
 ORDER BY
   CASE WHEN d.source_key IN ('dexscreener_trending_5m','geckoterminal_trending_5m') THEN 0 WHEN d.source_key='dexscreener_profiles_flow' THEN 1 ELSE 2 END,
   greatest(coalesce(d.buys_m5,0) - coalesce(d.sells_m5,0),0) DESC,
   coalesce(d.buys_m5,0) DESC,
   d.observed_at DESC,
   d.mint
 LIMIT 48;
$function$;

COMMIT;
