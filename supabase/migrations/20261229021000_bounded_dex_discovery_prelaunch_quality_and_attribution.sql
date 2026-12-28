-- Bounded DEX discovery, real eligibility-based fallback, stable attribution and Pre-Launch quality ordering.
SET LOCAL lock_timeout = '3s';
-- Narrow Discovery market candidates; identical legacy DEX price, liquidity and flow floors.
CREATE OR REPLACE FUNCTION sniper.dex_discovery_market_candidates()
RETURNS TABLE(mint text,pair_address text,dex_id text,quote_mint text,liquidity_usd numeric,
 volume_h1_usd numeric,buys_m5 integer,sells_m5 integer,change_m5_pct numeric,
 observed_at timestamptz,market_cap_usd numeric,source_key text)
LANGUAGE sql STABLE SET search_path TO ''
AS $function$
 SELECT c.mint,c.pair_address,c.dex_id,c.quote_mint,c.liquidity_usd,c.volume_h1_usd,
        c.buys_m5,c.sells_m5,c.change_m5_pct,
        least(c.last_seen_at,c.liquidity_observed_at) AS observed_at,c.market_cap_usd,k.source_key
 FROM public.sniper_discovery_candidates c
 JOIN public.sniper_smart_money_source_settings cfg ON cfg.singleton IS TRUE
 CROSS JOIN LATERAL (
   SELECT sk AS source_key FROM pg_catalog.unnest(c.source_keys) sk
   WHERE sk IN ('dexscreener_active','geckoterminal_new_pools')
     AND cfg.discovery_sources #>> '{dex_selection,enabled}'='true'
     AND cfg.discovery_sources #>> ARRAY['dex_selection','sources',sk]='true'
     AND CASE WHEN pg_catalog.pg_input_is_valid(c.source_details->sk->>'observed_at','timestamptz')
         THEN (c.source_details->sk->>'observed_at')::timestamptz
           BETWEEN pg_catalog.now()-interval '45 seconds' AND pg_catalog.now()+interval '5 seconds'
         ELSE false END
   ORDER BY sk LIMIT 1
 ) k
 WHERE c.pair_address ~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'
   AND c.dex_id IN ('raydium','orca','meteora','pumpswap','pump-amm')
   AND c.quote_mint IN ('So11111111111111111111111111111111111111112','EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v')
   AND c.liquidity_usd>=1500 AND c.volume_h1_usd>=750
   AND c.market_observed_fields @> ARRAY['volume_h1_usd','buys_m5','sells_m5','change_m5_pct']::text[]
   AND c.buys_m5>=1 AND c.sells_m5>=0 AND c.buys_m5>=c.sells_m5
   AND c.change_m5_pct BETWEEN 0.1 AND 20
   AND c.last_seen_at BETWEEN pg_catalog.now()-interval '45 seconds' AND pg_catalog.now()+interval '5 seconds'
   AND c.liquidity_observed_at BETWEEN pg_catalog.now()-interval '45 seconds' AND pg_catalog.now()+interval '5 seconds'
 ORDER BY c.last_seen_at DESC,c.volume_h1_usd DESC,c.mint
 LIMIT 12;
$function$;
REVOKE ALL ON FUNCTION sniper.dex_discovery_market_candidates() FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION sniper.dex_discovery_market_candidates() TO service_role;

-- Watch admission is read-only and bounded; no claim, order or reserve is created.
CREATE OR REPLACE FUNCTION public.sniper_live_dex_discovery_watch_targets()
RETURNS TABLE(mint text,source_key text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO ''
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
 WHERE EXISTS (SELECT 1 FROM admissible a WHERE NOT EXISTS (
     SELECT 1 FROM sniper.positions p WHERE p.telegram_id=a.telegram_id AND p.mint=d.mint
       AND p.status IN ('buy_pending','open','sell_pending','parked'))
   AND NOT EXISTS (SELECT 1 FROM sniper.live_orders o WHERE o.telegram_id=a.telegram_id AND o.mint=d.mint
     AND o.side='buy' AND (o.status IN ('prepared','broadcasting','submitted','unknown')
       OR (o.status='confirmed' AND NOT EXISTS(SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id)))))
 ORDER BY d.observed_at DESC,d.volume_h1_usd DESC,d.mint LIMIT 4;
$function$;
REVOKE ALL ON FUNCTION public.sniper_live_dex_discovery_watch_targets() FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_dex_discovery_watch_targets() TO service_role;

-- Preserve source chronology between independent ingest batches. Provider
-- presence has separate first/last metadata; observed_at retains its existing
-- trading-freshness semantics. A delayed message cannot replace a newer event.
CREATE OR REPLACE FUNCTION sniper.merge_discovery_source_details(p_current jsonb,p_incoming jsonb)
RETURNS jsonb LANGUAGE plpgsql STABLE SET search_path TO ''
AS $function$
DECLARE
  v_result jsonb := coalesce(p_current,'{}'::jsonb);
  v record;
  v_old jsonb;
  v_detail jsonb;
  v_old_at timestamptz;
  v_new_at timestamptz;
BEGIN
  FOR v IN SELECT key,value FROM pg_catalog.jsonb_each(coalesce(p_incoming,'{}'::jsonb)) LOOP
    IF pg_catalog.jsonb_typeof(v.value) <> 'object' THEN CONTINUE; END IF;
    v_old := v_result->v.key;
    v_detail := v.value;
    IF pg_catalog.pg_input_is_valid(v_old->>'source_message_at','timestamptz') THEN
      IF NOT coalesce(pg_catalog.pg_input_is_valid(v_detail->>'source_message_at','timestamptz'),false) THEN CONTINUE; END IF;
      IF (v_detail->>'source_message_at')::timestamptz < (v_old->>'source_message_at')::timestamptz THEN CONTINUE; END IF;
    END IF;
    IF v.key IN ('dexscreener_active','geckoterminal_new_pools') AND
       pg_catalog.pg_input_is_valid(v_detail->>'observed_at','timestamptz') THEN
      v_new_at := (v_detail->>'observed_at')::timestamptz;
      IF pg_catalog.pg_input_is_valid(v_old->>'observed_at','timestamptz') THEN
        v_old_at := (v_old->>'observed_at')::timestamptz;
        IF v_new_at < v_old_at THEN CONTINUE; END IF;
      END IF;
      v_detail := v_detail || pg_catalog.jsonb_build_object(
        'first_observed_at',coalesce(v_old->>'first_observed_at',v_old->>'observed_at',v_detail->>'observed_at'),
        'last_observed_at',v_detail->>'observed_at');
    END IF;
    v_result := pg_catalog.jsonb_set(v_result,ARRAY[v.key],v_detail,true);
  END LOOP;
  RETURN v_result;
END;
$function$;
REVOKE ALL ON FUNCTION sniper.merge_discovery_source_details(jsonb,jsonb) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION sniper.merge_discovery_source_details(jsonb,jsonb) TO service_role;

DO $patch$
DECLARE
  v text := pg_catalog.pg_get_functiondef('public.sniper_live_dex_entry_candidates()'::pg_catalog.regprocedure);
BEGIN
  IF v = $after$CREATE OR REPLACE FUNCTION public.sniper_live_dex_entry_candidates()
 RETURNS TABLE(telegram_id bigint, mint text, launch_at timestamp with time zone, entry_at timestamp with time zone, entry_price_sol numeric, entry_trader text, max_trade_sol numeric, max_slippage_bps integer)
 LANGUAGE sql
 SECURITY DEFINER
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
), discovery_signals AS MATERIALIZED (
  SELECT c.mint,c.pair_address,c.dex_id,c.quote_mint,c.liquidity_usd,c.volume_h1_usd,
         c.buys_m5,c.sells_m5,c.change_m5_pct,c.observed_at,c.market_cap_usd,
         'discovery'::text AS signal_lane,l.creator,l.event_at AS launch_event,l.is_mayhem
  FROM sniper.dex_discovery_market_candidates() c
  LEFT JOIN sniper.launches l ON l.mint=c.mint
  WHERE NOT EXISTS (SELECT 1 FROM active_signals a WHERE a.mint=c.mint)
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
    AND f.initial_buy_price>0
    AND f.last_price BETWEEN f.initial_buy_price*1.002 AND f.initial_buy_price*1.20
    AND (d.signal_lane <> 'trending' OR (
      f.buy_sol >= 1.25*f.sell_sol
      AND f.last_price BETWEEN f.initial_buy_price*1.002 AND f.initial_buy_price*1.20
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
  AND NOT EXISTS (
    SELECT 1 FROM sniper.dex_entry_orders r
    WHERE r.telegram_id=s.telegram_id AND r.mint=d.mint
      AND r.cycle_at=coalesce(c.closed_at,'epoch'::timestamptz)
  )
  AND (
    (SELECT count(*) FROM sniper.positions p
     WHERE p.telegram_id=s.telegram_id AND p.status IN ('buy_pending','open','sell_pending'))
    +
    (SELECT count(*) FROM sniper.live_orders o
     WHERE o.telegram_id=s.telegram_id AND o.side='buy'
       AND (o.status IN ('prepared','broadcasting','submitted','unknown')
         OR (o.status='confirmed' AND NOT EXISTS (
           SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id
         ))))
  )<sniper.live_effective_open_limit(s.telegram_id,s.max_open_positions)
ORDER BY CASE WHEN coalesce(d.market_cap_usd,d.trade_market_cap_usd) BETWEEN 100000 AND 150000 THEN 0 ELSE 1 END,
         d.last_at DESC,d.buy_sol-d.sell_sol DESC,d.mint
LIMIT 50;
$function$
$after$ THEN RETURN; END IF;
  IF v IS DISTINCT FROM $before$CREATE OR REPLACE FUNCTION public.sniper_live_dex_entry_candidates()
 RETURNS TABLE(telegram_id bigint, mint text, launch_at timestamp with time zone, entry_at timestamp with time zone, entry_price_sol numeric, entry_trader text, max_trade_sol numeric, max_slippage_bps integer)
 LANGUAGE sql
 SECURITY DEFINER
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
  FROM active_signals d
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
    AND f.initial_buy_price>0
    AND f.last_price BETWEEN f.initial_buy_price*1.002 AND f.initial_buy_price*1.20
    AND (d.signal_lane <> 'trending' OR (
      f.buy_sol >= 1.25*f.sell_sol
      AND f.last_price BETWEEN f.initial_buy_price*1.002 AND f.initial_buy_price*1.20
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
  AND NOT EXISTS (
    SELECT 1 FROM sniper.dex_entry_orders r
    WHERE r.telegram_id=s.telegram_id AND r.mint=d.mint
      AND r.cycle_at=coalesce(c.closed_at,'epoch'::timestamptz)
  )
  AND (
    (SELECT count(*) FROM sniper.positions p
     WHERE p.telegram_id=s.telegram_id AND p.status IN ('buy_pending','open','sell_pending'))
    +
    (SELECT count(*) FROM sniper.live_orders o
     WHERE o.telegram_id=s.telegram_id AND o.side='buy'
       AND (o.status IN ('prepared','broadcasting','submitted','unknown')
         OR (o.status='confirmed' AND NOT EXISTS (
           SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id
         ))))
  )<s.max_open_positions
ORDER BY CASE WHEN coalesce(d.market_cap_usd,d.trade_market_cap_usd) BETWEEN 100000 AND 150000 THEN 0 ELSE 1 END,
         d.last_at DESC,d.buy_sol-d.sell_sol DESC,d.mint
LIMIT 50;
$function$
$before$ THEN
    RAISE EXCEPTION 'Definition drift: public.sniper_live_dex_entry_candidates(); refusing to overwrite concurrent changes';
  END IF;
  EXECUTE $after$CREATE OR REPLACE FUNCTION public.sniper_live_dex_entry_candidates()
 RETURNS TABLE(telegram_id bigint, mint text, launch_at timestamp with time zone, entry_at timestamp with time zone, entry_price_sol numeric, entry_trader text, max_trade_sol numeric, max_slippage_bps integer)
 LANGUAGE sql
 SECURITY DEFINER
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
), discovery_signals AS MATERIALIZED (
  SELECT c.mint,c.pair_address,c.dex_id,c.quote_mint,c.liquidity_usd,c.volume_h1_usd,
         c.buys_m5,c.sells_m5,c.change_m5_pct,c.observed_at,c.market_cap_usd,
         'discovery'::text AS signal_lane,l.creator,l.event_at AS launch_event,l.is_mayhem
  FROM sniper.dex_discovery_market_candidates() c
  LEFT JOIN sniper.launches l ON l.mint=c.mint
  WHERE NOT EXISTS (SELECT 1 FROM active_signals a WHERE a.mint=c.mint)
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
    AND f.initial_buy_price>0
    AND f.last_price BETWEEN f.initial_buy_price*1.002 AND f.initial_buy_price*1.20
    AND (d.signal_lane <> 'trending' OR (
      f.buy_sol >= 1.25*f.sell_sol
      AND f.last_price BETWEEN f.initial_buy_price*1.002 AND f.initial_buy_price*1.20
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
  AND NOT EXISTS (
    SELECT 1 FROM sniper.dex_entry_orders r
    WHERE r.telegram_id=s.telegram_id AND r.mint=d.mint
      AND r.cycle_at=coalesce(c.closed_at,'epoch'::timestamptz)
  )
  AND (
    (SELECT count(*) FROM sniper.positions p
     WHERE p.telegram_id=s.telegram_id AND p.status IN ('buy_pending','open','sell_pending'))
    +
    (SELECT count(*) FROM sniper.live_orders o
     WHERE o.telegram_id=s.telegram_id AND o.side='buy'
       AND (o.status IN ('prepared','broadcasting','submitted','unknown')
         OR (o.status='confirmed' AND NOT EXISTS (
           SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id
         ))))
  )<sniper.live_effective_open_limit(s.telegram_id,s.max_open_positions)
ORDER BY CASE WHEN coalesce(d.market_cap_usd,d.trade_market_cap_usd) BETWEEN 100000 AND 150000 THEN 0 ELSE 1 END,
         d.last_at DESC,d.buy_sol-d.sell_sol DESC,d.mint
LIMIT 50;
$function$
$after$;
END;
$patch$;
DO $patch$
DECLARE
  v text := pg_catalog.pg_get_functiondef('public.sniper_live_entry_candidates_mux_v2()'::pg_catalog.regprocedure);
BEGIN
  IF v = $after$CREATE OR REPLACE FUNCTION public.sniper_live_entry_candidates_mux_v2()
 RETURNS TABLE(telegram_id bigint, mint text, launch_at timestamp with time zone, entry_at timestamp with time zone, entry_price_sol numeric, entry_trader text, max_trade_sol numeric, max_slippage_bps integer, execution_route text, source_keys text[], source_details jsonb)
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
#variable_conflict use_column
BEGIN
  -- Same account-wide capacity calculation as all three existing entry lanes.
  -- Include unresolved BUYs, including confirmed orders without a fill.
  IF NOT EXISTS (
    SELECT 1
    FROM sniper.user_settings s
    WHERE s.mode='live' AND s.enabled IS TRUE AND s.live_armed IS TRUE
      AND s.live_confirmed_at IS NOT NULL
      AND EXISTS (
        SELECT 1 FROM sniper.wallets w
        WHERE w.telegram_id=s.telegram_id AND w.status='active'
          AND w.custody_mode='managed' AND w.vault_secret_id IS NOT NULL
      )
      AND (
        (SELECT count(*) FROM sniper.positions p
         WHERE p.telegram_id=s.telegram_id
           AND p.status IN ('buy_pending','open','sell_pending'))
        +
        (SELECT count(*) FROM sniper.live_orders o
         WHERE o.telegram_id=s.telegram_id AND o.side='buy'
           AND (o.status IN ('prepared','broadcasting','submitted','unknown')
             OR (o.status='confirmed' AND NOT EXISTS (
               SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id
             ))))
      ) < sniper.live_effective_open_limit(s.telegram_id,s.max_open_positions)
  ) THEN
    RETURN;
  END IF;
  RETURN QUERY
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
  -- Explicit eligible Boost/Ads keep priority. An actual DEX-eligible row,
  -- not source membership alone, can own this user/mint. Otherwise Boost stays.
  WHERE NOT EXISTS (SELECT 1 FROM dex d WHERE d.telegram_id=b.telegram_id AND d.mint=b.mint)
     OR EXISTS (
       SELECT 1 FROM public.sniper_discovery_candidates c
       JOIN public.sniper_smart_money_source_settings cfg ON cfg.singleton IS TRUE
       CROSS JOIN LATERAL pg_catalog.unnest(c.source_keys) sk
       WHERE c.mint=b.mint
         AND sk IN ('dex_latest_boost','dex_top_boost','dex_latest_ads')
         AND cfg.discovery_sources #>> '{boost_listing,enabled}'='true'
         AND cfg.discovery_sources #>> ARRAY['boost_listing','sources',sk]='true'
         AND CASE WHEN pg_catalog.pg_input_is_valid(c.source_details->sk->>'observed_at','timestamptz')
           THEN (c.source_details->sk->>'observed_at')::timestamptz
             BETWEEN pg_catalog.now()-interval '180 seconds' AND pg_catalog.now()+interval '5 seconds'
           ELSE false END
     )
),
merged AS (
  -- Boost/Ads first; DEX qualifies independently; Boost remains fallback.
  -- First matching lane owns the mint per user.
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
         'provider_presence', COALESCE(dc.provider_presence, '{}'::jsonb),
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
            <= CASE WHEN m.execution_route = 'boost_listing' THEN dcc.last_seen_at ELSE m.entry_at END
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
            <= CASE WHEN m.execution_route = 'boost_listing' THEN dcc.last_seen_at ELSE m.entry_at END
    ), '{}'::jsonb) AS source_details,
    -- Observations after the trade are telemetry only; never add them to source_keys.
    COALESCE((SELECT jsonb_object_agg(sk, dcc.source_details->sk)
      FROM pg_catalog.unnest(dcc.source_keys) sk
      JOIN public.sniper_smart_money_source_settings cfg ON cfg.singleton IS TRUE
      WHERE sk IN ('dexscreener_active','geckoterminal_new_pools')
        AND cfg.discovery_sources #>> '{dex_selection,enabled}'='true'
        AND cfg.discovery_sources #>> ARRAY['dex_selection','sources',sk]='true'
        AND CASE WHEN pg_catalog.pg_input_is_valid(dcc.source_details->sk->>'observed_at','timestamptz')
          THEN (dcc.source_details->sk->>'observed_at')::timestamptz
            BETWEEN pg_catalog.now()-interval '45 seconds' AND pg_catalog.now()+interval '5 seconds'
          ELSE false END), '{}'::jsonb) AS provider_presence
  FROM public.sniper_discovery_candidates dcc
  WHERE dcc.mint=m.mint
  ORDER BY dcc.last_seen_at DESC
  LIMIT 1
) dc ON true
LEFT JOIN LATERAL (
  SELECT detail.value AS signal,
         (detail.value->>'source_message_at')::timestamptz AS message_at
  FROM jsonb_each(coalesce(dc.source_details,'{}'::jsonb)) detail
  WHERE m.execution_route = 'boost_listing'
    AND (detail.key='telegram:gmgn' OR left(detail.key,5)='gmgn_')
    AND CASE WHEN pg_catalog.pg_input_is_valid(detail.value->>'source_message_at','timestamptz')
               AND pg_catalog.pg_input_is_valid(detail.value->>'observed_at','timestamptz')
        THEN (detail.value->>'source_message_at')::timestamptz BETWEEN pg_catalog.now()-interval '180 seconds' AND pg_catalog.now()+interval '5 seconds'
         AND (detail.value->>'observed_at')::timestamptz BETWEEN pg_catalog.now()-interval '180 seconds' AND pg_catalog.now()+interval '5 seconds'
        ELSE false END
  ORDER BY message_at DESC
  LIMIT 1
) gmgn ON true
LEFT JOIN LATERAL (
 SELECT
  CASE WHEN jsonb_typeof(gmgn.signal->'metrics'->'market_cap_usd')='number' THEN (gmgn.signal->'metrics'->>'market_cap_usd')::numeric END cap,
  CASE WHEN jsonb_typeof(gmgn.signal->'metrics'->'holders')='number' THEN (gmgn.signal->'metrics'->>'holders')::numeric END holders,
  CASE WHEN jsonb_typeof(gmgn.signal->'metrics'->'volume_5m_usd')='number' THEN (gmgn.signal->'metrics'->>'volume_5m_usd')::numeric END volume,
  CASE WHEN jsonb_typeof(gmgn.signal->'metrics'->'price_change_5m_pct')='number' THEN (gmgn.signal->'metrics'->>'price_change_5m_pct')::numeric END growth
) metrics ON true
ORDER BY m.ordinality,m.entry_at DESC,m.mint
LIMIT 100;
END;
$function$
$after$ THEN RETURN; END IF;
  IF v IS DISTINCT FROM $before$CREATE OR REPLACE FUNCTION public.sniper_live_entry_candidates_mux_v2()
 RETURNS TABLE(telegram_id bigint, mint text, launch_at timestamp with time zone, entry_at timestamp with time zone, entry_price_sol numeric, entry_trader text, max_trade_sol numeric, max_slippage_bps integer, execution_route text, source_keys text[], source_details jsonb)
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
#variable_conflict use_column
BEGIN
  -- Same account-wide capacity calculation as all three existing entry lanes.
  -- Include unresolved BUYs, including confirmed orders without a fill.
  IF NOT EXISTS (
    SELECT 1
    FROM sniper.user_settings s
    WHERE s.mode='live' AND s.enabled IS TRUE AND s.live_armed IS TRUE
      AND s.live_confirmed_at IS NOT NULL
      AND EXISTS (
        SELECT 1 FROM sniper.wallets w
        WHERE w.telegram_id=s.telegram_id AND w.status='active'
          AND w.custody_mode='managed' AND w.vault_secret_id IS NOT NULL
      )
      AND (
        (SELECT count(*) FROM sniper.positions p
         WHERE p.telegram_id=s.telegram_id
           AND p.status IN ('buy_pending','open','sell_pending'))
        +
        (SELECT count(*) FROM sniper.live_orders o
         WHERE o.telegram_id=s.telegram_id AND o.side='buy'
           AND (o.status IN ('prepared','broadcasting','submitted','unknown')
             OR (o.status='confirmed' AND NOT EXISTS (
               SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id
             ))))
      ) < sniper.live_effective_open_limit(s.telegram_id,s.max_open_positions)
  ) THEN
    RETURN;
  END IF;
  RETURN QUERY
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
            <= CASE WHEN m.execution_route = 'boost_listing' THEN dcc.last_seen_at ELSE m.entry_at END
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
            <= CASE WHEN m.execution_route = 'boost_listing' THEN dcc.last_seen_at ELSE m.entry_at END
    ), '{}'::jsonb) AS source_details
  FROM public.sniper_discovery_candidates dcc
  WHERE dcc.mint=m.mint
  ORDER BY dcc.last_seen_at DESC
  LIMIT 1
) dc ON true
LEFT JOIN LATERAL (
  SELECT detail.value AS signal,
         (detail.value->>'source_message_at')::timestamptz AS message_at
  FROM jsonb_each(coalesce(dc.source_details,'{}'::jsonb)) detail
  WHERE m.execution_route = 'boost_listing'
    AND (detail.key='telegram:gmgn' OR left(detail.key,5)='gmgn_')
    AND CASE WHEN pg_catalog.pg_input_is_valid(detail.value->>'source_message_at','timestamptz')
               AND pg_catalog.pg_input_is_valid(detail.value->>'observed_at','timestamptz')
        THEN (detail.value->>'source_message_at')::timestamptz BETWEEN pg_catalog.now()-interval '180 seconds' AND pg_catalog.now()+interval '5 seconds'
         AND (detail.value->>'observed_at')::timestamptz BETWEEN pg_catalog.now()-interval '180 seconds' AND pg_catalog.now()+interval '5 seconds'
        ELSE false END
  ORDER BY message_at DESC
  LIMIT 1
) gmgn ON true
LEFT JOIN LATERAL (
 SELECT
  CASE WHEN jsonb_typeof(gmgn.signal->'metrics'->'market_cap_usd')='number' THEN (gmgn.signal->'metrics'->>'market_cap_usd')::numeric END cap,
  CASE WHEN jsonb_typeof(gmgn.signal->'metrics'->'holders')='number' THEN (gmgn.signal->'metrics'->>'holders')::numeric END holders,
  CASE WHEN jsonb_typeof(gmgn.signal->'metrics'->'volume_5m_usd')='number' THEN (gmgn.signal->'metrics'->>'volume_5m_usd')::numeric END volume,
  CASE WHEN jsonb_typeof(gmgn.signal->'metrics'->'price_change_5m_pct')='number' THEN (gmgn.signal->'metrics'->>'price_change_5m_pct')::numeric END growth
) metrics ON true
ORDER BY m.ordinality,m.entry_at DESC,m.mint
LIMIT 100;
END;
$function$
$before$ THEN
    RAISE EXCEPTION 'Definition drift: public.sniper_live_entry_candidates_mux_v2(); refusing to overwrite concurrent changes';
  END IF;
  EXECUTE $after$CREATE OR REPLACE FUNCTION public.sniper_live_entry_candidates_mux_v2()
 RETURNS TABLE(telegram_id bigint, mint text, launch_at timestamp with time zone, entry_at timestamp with time zone, entry_price_sol numeric, entry_trader text, max_trade_sol numeric, max_slippage_bps integer, execution_route text, source_keys text[], source_details jsonb)
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
#variable_conflict use_column
BEGIN
  -- Same account-wide capacity calculation as all three existing entry lanes.
  -- Include unresolved BUYs, including confirmed orders without a fill.
  IF NOT EXISTS (
    SELECT 1
    FROM sniper.user_settings s
    WHERE s.mode='live' AND s.enabled IS TRUE AND s.live_armed IS TRUE
      AND s.live_confirmed_at IS NOT NULL
      AND EXISTS (
        SELECT 1 FROM sniper.wallets w
        WHERE w.telegram_id=s.telegram_id AND w.status='active'
          AND w.custody_mode='managed' AND w.vault_secret_id IS NOT NULL
      )
      AND (
        (SELECT count(*) FROM sniper.positions p
         WHERE p.telegram_id=s.telegram_id
           AND p.status IN ('buy_pending','open','sell_pending'))
        +
        (SELECT count(*) FROM sniper.live_orders o
         WHERE o.telegram_id=s.telegram_id AND o.side='buy'
           AND (o.status IN ('prepared','broadcasting','submitted','unknown')
             OR (o.status='confirmed' AND NOT EXISTS (
               SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id
             ))))
      ) < sniper.live_effective_open_limit(s.telegram_id,s.max_open_positions)
  ) THEN
    RETURN;
  END IF;
  RETURN QUERY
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
  -- Explicit eligible Boost/Ads keep priority. An actual DEX-eligible row,
  -- not source membership alone, can own this user/mint. Otherwise Boost stays.
  WHERE NOT EXISTS (SELECT 1 FROM dex d WHERE d.telegram_id=b.telegram_id AND d.mint=b.mint)
     OR EXISTS (
       SELECT 1 FROM public.sniper_discovery_candidates c
       JOIN public.sniper_smart_money_source_settings cfg ON cfg.singleton IS TRUE
       CROSS JOIN LATERAL pg_catalog.unnest(c.source_keys) sk
       WHERE c.mint=b.mint
         AND sk IN ('dex_latest_boost','dex_top_boost','dex_latest_ads')
         AND cfg.discovery_sources #>> '{boost_listing,enabled}'='true'
         AND cfg.discovery_sources #>> ARRAY['boost_listing','sources',sk]='true'
         AND CASE WHEN pg_catalog.pg_input_is_valid(c.source_details->sk->>'observed_at','timestamptz')
           THEN (c.source_details->sk->>'observed_at')::timestamptz
             BETWEEN pg_catalog.now()-interval '180 seconds' AND pg_catalog.now()+interval '5 seconds'
           ELSE false END
     )
),
merged AS (
  -- Boost/Ads first; DEX qualifies independently; Boost remains fallback.
  -- First matching lane owns the mint per user.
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
         'provider_presence', COALESCE(dc.provider_presence, '{}'::jsonb),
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
            <= CASE WHEN m.execution_route = 'boost_listing' THEN dcc.last_seen_at ELSE m.entry_at END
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
            <= CASE WHEN m.execution_route = 'boost_listing' THEN dcc.last_seen_at ELSE m.entry_at END
    ), '{}'::jsonb) AS source_details,
    -- Observations after the trade are telemetry only; never add them to source_keys.
    COALESCE((SELECT jsonb_object_agg(sk, dcc.source_details->sk)
      FROM pg_catalog.unnest(dcc.source_keys) sk
      JOIN public.sniper_smart_money_source_settings cfg ON cfg.singleton IS TRUE
      WHERE sk IN ('dexscreener_active','geckoterminal_new_pools')
        AND cfg.discovery_sources #>> '{dex_selection,enabled}'='true'
        AND cfg.discovery_sources #>> ARRAY['dex_selection','sources',sk]='true'
        AND CASE WHEN pg_catalog.pg_input_is_valid(dcc.source_details->sk->>'observed_at','timestamptz')
          THEN (dcc.source_details->sk->>'observed_at')::timestamptz
            BETWEEN pg_catalog.now()-interval '45 seconds' AND pg_catalog.now()+interval '5 seconds'
          ELSE false END), '{}'::jsonb) AS provider_presence
  FROM public.sniper_discovery_candidates dcc
  WHERE dcc.mint=m.mint
  ORDER BY dcc.last_seen_at DESC
  LIMIT 1
) dc ON true
LEFT JOIN LATERAL (
  SELECT detail.value AS signal,
         (detail.value->>'source_message_at')::timestamptz AS message_at
  FROM jsonb_each(coalesce(dc.source_details,'{}'::jsonb)) detail
  WHERE m.execution_route = 'boost_listing'
    AND (detail.key='telegram:gmgn' OR left(detail.key,5)='gmgn_')
    AND CASE WHEN pg_catalog.pg_input_is_valid(detail.value->>'source_message_at','timestamptz')
               AND pg_catalog.pg_input_is_valid(detail.value->>'observed_at','timestamptz')
        THEN (detail.value->>'source_message_at')::timestamptz BETWEEN pg_catalog.now()-interval '180 seconds' AND pg_catalog.now()+interval '5 seconds'
         AND (detail.value->>'observed_at')::timestamptz BETWEEN pg_catalog.now()-interval '180 seconds' AND pg_catalog.now()+interval '5 seconds'
        ELSE false END
  ORDER BY message_at DESC
  LIMIT 1
) gmgn ON true
LEFT JOIN LATERAL (
 SELECT
  CASE WHEN jsonb_typeof(gmgn.signal->'metrics'->'market_cap_usd')='number' THEN (gmgn.signal->'metrics'->>'market_cap_usd')::numeric END cap,
  CASE WHEN jsonb_typeof(gmgn.signal->'metrics'->'holders')='number' THEN (gmgn.signal->'metrics'->>'holders')::numeric END holders,
  CASE WHEN jsonb_typeof(gmgn.signal->'metrics'->'volume_5m_usd')='number' THEN (gmgn.signal->'metrics'->>'volume_5m_usd')::numeric END volume,
  CASE WHEN jsonb_typeof(gmgn.signal->'metrics'->'price_change_5m_pct')='number' THEN (gmgn.signal->'metrics'->>'price_change_5m_pct')::numeric END growth
) metrics ON true
ORDER BY m.ordinality,m.entry_at DESC,m.mint
LIMIT 100;
END;
$function$
$after$;
END;
$patch$;
DO $patch$
DECLARE
  v text := pg_catalog.pg_get_functiondef('public.sniper_pre_launch_ready_targets(integer)'::pg_catalog.regprocedure);
BEGIN
  IF v = $after$CREATE OR REPLACE FUNCTION public.sniper_pre_launch_ready_targets(p_limit integer DEFAULT 20)
 RETURNS TABLE(create_id bigint, mint text, creation_signature text, creation_slot bigint, bonding_curve text, creator text, attribution jsonb, telegram_id bigint, max_trade_sol numeric)
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
BEGIN
  RETURN QUERY
  -- Evaluate capacity and live confirmation once; this is only a hint,
  -- not an order reservation. The canonical locked order prepare is unchanged.
  WITH eligible_users AS MATERIALIZED (
    SELECT * FROM sniper.pre_launch_admissible_users()
  ), fresh AS MATERIALIZED (
    SELECT e.id, e.mint, e.creation_signature, e.creation_slot, e.bonding_curve,
           e.creator, e.attribution, e.received_at
    FROM sniper.pre_launch_create_events e
    WHERE e.status IN ('curve_ready','queued')
      AND e.received_at >= statement_timestamp()-interval '15 seconds'
      AND EXISTS (
        SELECT 1 FROM eligible_users u
        WHERE NOT EXISTS (
          SELECT 1 FROM sniper.pre_launch_create_claims c
          WHERE c.create_id=e.id AND c.telegram_id=u.telegram_id
            AND (c.completed_at IS NOT NULL
                 OR c.claimed_at >= statement_timestamp()-interval '30 seconds')
        )
      )
    ORDER BY e.received_at DESC,e.id DESC LIMIT 64
  ), market_ready AS MATERIALIZED (
    SELECT e.*, s.independent_buyers_5s, s.independent_buy_sol_3s, s.independent_buy_sol_5s, s.top_wallet_share, s.sell_sol_5s
    FROM fresh e
    CROSS JOIN LATERAL sniper.live_entry_flow_quality(e.mint,e.creator,statement_timestamp()) s
    WHERE s.independent_buyers_5s >= 2 AND s.independent_buy_sol_3s >= 0.1
      AND s.independent_buy_sol_5s >= 0.5
      AND s.independent_buy_sol_5s > s.sell_sol_5s
      AND s.top_wallet_share <= 0.55
  ), ranked AS (
    SELECT e.id AS create_id, e.mint, e.creation_signature, e.creation_slot,
           e.bonding_curve, e.creator,
           coalesce(e.attribution, '{}'::jsonb) ||
             jsonb_build_object('exclude_mayhem',u.exclude_mayhem,
               'pre_launch_received_at_ms',(extract(epoch FROM e.received_at)*1000)::bigint) AS attribution,
           u.telegram_id,u.max_trade_sol,u.free_slots,
           row_number() OVER(PARTITION BY u.telegram_id ORDER BY e.independent_buyers_5s DESC NULLS LAST,e.independent_buy_sol_3s DESC NULLS LAST,e.independent_buy_sol_5s DESC NULLS LAST,e.top_wallet_share ASC NULLS LAST,e.sell_sol_5s ASC NULLS LAST,e.received_at DESC,e.id DESC) AS user_rank,
           e.received_at,e.independent_buyers_5s,e.independent_buy_sol_3s,
           e.independent_buy_sol_5s,e.top_wallet_share,e.sell_sol_5s
    FROM market_ready e CROSS JOIN eligible_users u
    WHERE NOT EXISTS (
        SELECT 1 FROM sniper.pre_launch_create_claims existing
        WHERE existing.create_id=e.id AND existing.telegram_id=u.telegram_id
          AND (existing.completed_at IS NOT NULL
               OR existing.claimed_at >= statement_timestamp()-interval '30 seconds')
    )
    AND NOT EXISTS (
        SELECT 1 FROM sniper.positions p
        WHERE p.telegram_id=u.telegram_id AND p.wallet_id=u.wallet_id AND p.mint=e.mint
          AND p.status IN ('buy_pending','open','sell_pending','parked')
    )
    AND NOT EXISTS (
        SELECT 1 FROM sniper.live_orders o
        WHERE o.telegram_id=u.telegram_id AND o.mint=e.mint AND o.side='buy'
          AND (o.status IN ('prepared','broadcasting','submitted','unknown')
            OR (o.status='confirmed' AND NOT EXISTS (
                SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id
            )))
    )
  ), eligible AS (
    SELECT r.*
    FROM ranked r
    WHERE r.user_rank <= r.free_slots
    ORDER BY r.independent_buyers_5s DESC NULLS LAST,r.independent_buy_sol_3s DESC NULLS LAST,r.independent_buy_sol_5s DESC NULLS LAST,r.top_wallet_share ASC NULLS LAST,r.sell_sol_5s ASC NULLS LAST,r.received_at DESC,r.create_id DESC,r.telegram_id
    LIMIT greatest(1,least(coalesce(p_limit,4),4))
  ), claimed AS (
    INSERT INTO sniper.pre_launch_create_claims AS plc(create_id,telegram_id)
    SELECT eligible.create_id,eligible.telegram_id FROM eligible
    ON CONFLICT ON CONSTRAINT pre_launch_create_claims_pkey DO UPDATE
      SET claimed_at=clock_timestamp()
      WHERE plc.completed_at IS NULL
        AND plc.claimed_at < clock_timestamp()-interval '30 seconds'
    RETURNING plc.create_id AS claimed_create_id, plc.telegram_id AS claimed_telegram_id
  )
  SELECT e.create_id,e.mint,e.creation_signature,e.creation_slot,
         e.bonding_curve,e.creator,e.attribution,e.telegram_id,e.max_trade_sol
  FROM eligible e JOIN claimed c
    ON c.claimed_create_id=e.create_id AND c.claimed_telegram_id=e.telegram_id
  ORDER BY e.independent_buyers_5s DESC NULLS LAST,e.independent_buy_sol_3s DESC NULLS LAST,e.independent_buy_sol_5s DESC NULLS LAST,e.top_wallet_share ASC NULLS LAST,e.sell_sol_5s ASC NULLS LAST,e.received_at DESC,e.create_id DESC,e.telegram_id;
END;
$function$
$after$ THEN RETURN; END IF;
  IF v IS DISTINCT FROM $before$CREATE OR REPLACE FUNCTION public.sniper_pre_launch_ready_targets(p_limit integer DEFAULT 20)
 RETURNS TABLE(create_id bigint, mint text, creation_signature text, creation_slot bigint, bonding_curve text, creator text, attribution jsonb, telegram_id bigint, max_trade_sol numeric)
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
BEGIN
  RETURN QUERY
  -- Evaluate capacity and live confirmation once; this is only a hint,
  -- not an order reservation. The canonical locked order prepare is unchanged.
  WITH eligible_users AS MATERIALIZED (
    SELECT * FROM sniper.pre_launch_admissible_users()
  ), fresh AS MATERIALIZED (
    SELECT e.id, e.mint, e.creation_signature, e.creation_slot, e.bonding_curve,
           e.creator, e.attribution, e.received_at
    FROM sniper.pre_launch_create_events e
    WHERE e.status IN ('curve_ready','queued')
      AND e.received_at >= statement_timestamp()-interval '15 seconds'
      AND EXISTS (
        SELECT 1 FROM eligible_users u
        WHERE NOT EXISTS (
          SELECT 1 FROM sniper.pre_launch_create_claims c
          WHERE c.create_id=e.id AND c.telegram_id=u.telegram_id
            AND (c.completed_at IS NOT NULL
                 OR c.claimed_at >= statement_timestamp()-interval '30 seconds')
        )
      )
    ORDER BY e.received_at DESC,e.id DESC LIMIT 64
  ), market_ready AS MATERIALIZED (
    SELECT e.*
    FROM fresh e
    CROSS JOIN LATERAL sniper.live_entry_flow_quality(e.mint,e.creator,statement_timestamp()) s
    WHERE s.independent_buyers_5s >= 2 AND s.independent_buy_sol_3s >= 0.1
      AND s.independent_buy_sol_5s >= 0.5
      AND s.independent_buy_sol_5s > s.sell_sol_5s
      AND s.top_wallet_share <= 0.55
  ), ranked AS (
    SELECT e.id AS create_id, e.mint, e.creation_signature, e.creation_slot,
           e.bonding_curve, e.creator,
           coalesce(e.attribution, '{}'::jsonb) ||
             jsonb_build_object('exclude_mayhem',u.exclude_mayhem,
               'pre_launch_received_at_ms',(extract(epoch FROM e.received_at)*1000)::bigint) AS attribution,
           u.telegram_id,u.max_trade_sol,u.free_slots,
           row_number() OVER(PARTITION BY u.telegram_id ORDER BY e.received_at DESC,e.id DESC) AS user_rank,
           e.received_at
    FROM market_ready e CROSS JOIN eligible_users u
    WHERE NOT EXISTS (
        SELECT 1 FROM sniper.pre_launch_create_claims existing
        WHERE existing.create_id=e.id AND existing.telegram_id=u.telegram_id
          AND (existing.completed_at IS NOT NULL
               OR existing.claimed_at >= statement_timestamp()-interval '30 seconds')
    )
    AND NOT EXISTS (
        SELECT 1 FROM sniper.positions p
        WHERE p.telegram_id=u.telegram_id AND p.wallet_id=u.wallet_id AND p.mint=e.mint
          AND p.status IN ('buy_pending','open','sell_pending','parked')
    )
    AND NOT EXISTS (
        SELECT 1 FROM sniper.live_orders o
        WHERE o.telegram_id=u.telegram_id AND o.mint=e.mint AND o.side='buy'
          AND (o.status IN ('prepared','broadcasting','submitted','unknown')
            OR (o.status='confirmed' AND NOT EXISTS (
                SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id
            )))
    )
  ), eligible AS (
    SELECT r.*
    FROM ranked r
    WHERE r.user_rank <= r.free_slots
    ORDER BY r.received_at DESC,r.create_id DESC,r.telegram_id
    LIMIT greatest(1,least(coalesce(p_limit,4),4))
  ), claimed AS (
    INSERT INTO sniper.pre_launch_create_claims AS plc(create_id,telegram_id)
    SELECT eligible.create_id,eligible.telegram_id FROM eligible
    ON CONFLICT ON CONSTRAINT pre_launch_create_claims_pkey DO UPDATE
      SET claimed_at=clock_timestamp()
      WHERE plc.completed_at IS NULL
        AND plc.claimed_at < clock_timestamp()-interval '30 seconds'
    RETURNING plc.create_id AS claimed_create_id, plc.telegram_id AS claimed_telegram_id
  )
  SELECT e.create_id,e.mint,e.creation_signature,e.creation_slot,
         e.bonding_curve,e.creator,e.attribution,e.telegram_id,e.max_trade_sol
  FROM eligible e JOIN claimed c
    ON c.claimed_create_id=e.create_id AND c.claimed_telegram_id=e.telegram_id
  ORDER BY e.received_at DESC,e.create_id DESC,e.telegram_id;
END;
$function$
$before$ THEN
    RAISE EXCEPTION 'Definition drift: public.sniper_pre_launch_ready_targets(integer); refusing to overwrite concurrent changes';
  END IF;
  EXECUTE $after$CREATE OR REPLACE FUNCTION public.sniper_pre_launch_ready_targets(p_limit integer DEFAULT 20)
 RETURNS TABLE(create_id bigint, mint text, creation_signature text, creation_slot bigint, bonding_curve text, creator text, attribution jsonb, telegram_id bigint, max_trade_sol numeric)
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
BEGIN
  RETURN QUERY
  -- Evaluate capacity and live confirmation once; this is only a hint,
  -- not an order reservation. The canonical locked order prepare is unchanged.
  WITH eligible_users AS MATERIALIZED (
    SELECT * FROM sniper.pre_launch_admissible_users()
  ), fresh AS MATERIALIZED (
    SELECT e.id, e.mint, e.creation_signature, e.creation_slot, e.bonding_curve,
           e.creator, e.attribution, e.received_at
    FROM sniper.pre_launch_create_events e
    WHERE e.status IN ('curve_ready','queued')
      AND e.received_at >= statement_timestamp()-interval '15 seconds'
      AND EXISTS (
        SELECT 1 FROM eligible_users u
        WHERE NOT EXISTS (
          SELECT 1 FROM sniper.pre_launch_create_claims c
          WHERE c.create_id=e.id AND c.telegram_id=u.telegram_id
            AND (c.completed_at IS NOT NULL
                 OR c.claimed_at >= statement_timestamp()-interval '30 seconds')
        )
      )
    ORDER BY e.received_at DESC,e.id DESC LIMIT 64
  ), market_ready AS MATERIALIZED (
    SELECT e.*, s.independent_buyers_5s, s.independent_buy_sol_3s, s.independent_buy_sol_5s, s.top_wallet_share, s.sell_sol_5s
    FROM fresh e
    CROSS JOIN LATERAL sniper.live_entry_flow_quality(e.mint,e.creator,statement_timestamp()) s
    WHERE s.independent_buyers_5s >= 2 AND s.independent_buy_sol_3s >= 0.1
      AND s.independent_buy_sol_5s >= 0.5
      AND s.independent_buy_sol_5s > s.sell_sol_5s
      AND s.top_wallet_share <= 0.55
  ), ranked AS (
    SELECT e.id AS create_id, e.mint, e.creation_signature, e.creation_slot,
           e.bonding_curve, e.creator,
           coalesce(e.attribution, '{}'::jsonb) ||
             jsonb_build_object('exclude_mayhem',u.exclude_mayhem,
               'pre_launch_received_at_ms',(extract(epoch FROM e.received_at)*1000)::bigint) AS attribution,
           u.telegram_id,u.max_trade_sol,u.free_slots,
           row_number() OVER(PARTITION BY u.telegram_id ORDER BY e.independent_buyers_5s DESC NULLS LAST,e.independent_buy_sol_3s DESC NULLS LAST,e.independent_buy_sol_5s DESC NULLS LAST,e.top_wallet_share ASC NULLS LAST,e.sell_sol_5s ASC NULLS LAST,e.received_at DESC,e.id DESC) AS user_rank,
           e.received_at,e.independent_buyers_5s,e.independent_buy_sol_3s,
           e.independent_buy_sol_5s,e.top_wallet_share,e.sell_sol_5s
    FROM market_ready e CROSS JOIN eligible_users u
    WHERE NOT EXISTS (
        SELECT 1 FROM sniper.pre_launch_create_claims existing
        WHERE existing.create_id=e.id AND existing.telegram_id=u.telegram_id
          AND (existing.completed_at IS NOT NULL
               OR existing.claimed_at >= statement_timestamp()-interval '30 seconds')
    )
    AND NOT EXISTS (
        SELECT 1 FROM sniper.positions p
        WHERE p.telegram_id=u.telegram_id AND p.wallet_id=u.wallet_id AND p.mint=e.mint
          AND p.status IN ('buy_pending','open','sell_pending','parked')
    )
    AND NOT EXISTS (
        SELECT 1 FROM sniper.live_orders o
        WHERE o.telegram_id=u.telegram_id AND o.mint=e.mint AND o.side='buy'
          AND (o.status IN ('prepared','broadcasting','submitted','unknown')
            OR (o.status='confirmed' AND NOT EXISTS (
                SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id
            )))
    )
  ), eligible AS (
    SELECT r.*
    FROM ranked r
    WHERE r.user_rank <= r.free_slots
    ORDER BY r.independent_buyers_5s DESC NULLS LAST,r.independent_buy_sol_3s DESC NULLS LAST,r.independent_buy_sol_5s DESC NULLS LAST,r.top_wallet_share ASC NULLS LAST,r.sell_sol_5s ASC NULLS LAST,r.received_at DESC,r.create_id DESC,r.telegram_id
    LIMIT greatest(1,least(coalesce(p_limit,4),4))
  ), claimed AS (
    INSERT INTO sniper.pre_launch_create_claims AS plc(create_id,telegram_id)
    SELECT eligible.create_id,eligible.telegram_id FROM eligible
    ON CONFLICT ON CONSTRAINT pre_launch_create_claims_pkey DO UPDATE
      SET claimed_at=clock_timestamp()
      WHERE plc.completed_at IS NULL
        AND plc.claimed_at < clock_timestamp()-interval '30 seconds'
    RETURNING plc.create_id AS claimed_create_id, plc.telegram_id AS claimed_telegram_id
  )
  SELECT e.create_id,e.mint,e.creation_signature,e.creation_slot,
         e.bonding_curve,e.creator,e.attribution,e.telegram_id,e.max_trade_sol
  FROM eligible e JOIN claimed c
    ON c.claimed_create_id=e.create_id AND c.claimed_telegram_id=e.telegram_id
  ORDER BY e.independent_buyers_5s DESC NULLS LAST,e.independent_buy_sol_3s DESC NULLS LAST,e.independent_buy_sol_5s DESC NULLS LAST,e.top_wallet_share ASC NULLS LAST,e.sell_sol_5s ASC NULLS LAST,e.received_at DESC,e.create_id DESC,e.telegram_id;
END;
$function$
$after$;
END;
$patch$;
DO $patch$
DECLARE
  v text := pg_catalog.pg_get_functiondef('public.sniper_discovery_upsert_batch(jsonb)'::pg_catalog.regprocedure);
BEGIN
  IF v = $after$CREATE OR REPLACE FUNCTION public.sniper_discovery_upsert_batch(p_rows jsonb)
 RETURNS integer
 LANGUAGE plpgsql
 SET search_path TO 'public', 'pg_temp'
AS $function$
declare
  v_count integer := 0;
begin
  PERFORM pg_catalog.pg_advisory_xact_lock_shared(83204926::bigint);
  if jsonb_typeof(p_rows) <> 'array' or jsonb_array_length(p_rows) > 250 then
    raise exception 'invalid_discovery_batch';
  end if;
  insert into public.sniper_discovery_candidates as current (
    mint, token_name, token_symbol, pair_address, dex_id, quote_mint,
    price_usd, liquidity_usd, volume_m5_usd, volume_h1_usd,
    buys_m5, sells_m5, change_m5_pct, market_cap_usd,
    source_keys, source_details, source_mentions, last_seen_at, updated_at,
    market_observed_fields, liquidity_observed_at
  )
  select
    x.mint, left(x.token_name, 96), left(x.token_symbol, 24),
    nullif(left(x.pair_address, 128),''), nullif(left(x.dex_id, 48),''), nullif(left(x.quote_mint, 64),''),
    x.price_usd, greatest(coalesce(x.liquidity_usd,0),0),
    greatest(coalesce(x.volume_m5_usd,0),0), greatest(coalesce(x.volume_h1_usd,0),0),
    greatest(coalesce(x.buys_m5,0),0), greatest(coalesce(x.sells_m5,0),0),
    coalesce(x.change_m5_pct,0), x.market_cap_usd,
    coalesce(x.source_keys, '{}'), sniper.merge_discovery_source_details('{}'::jsonb,x.source_details),
    greatest(coalesce(x.source_mentions,0),0), now(), now(),
    array_remove(array[
      case when (nullif(x.pair_address,'') is not null) and x.liquidity_usd >= 0 then 'liquidity_usd'::text end,
      case when (nullif(x.pair_address,'') is not null or 'volume_m5_usd' = any(coalesce(x.market_observed_fields,'{}'::text[]))) and x.volume_m5_usd >= 0 then 'volume_m5_usd'::text end,
      case when (nullif(x.pair_address,'') is not null) and x.volume_h1_usd >= 0 then 'volume_h1_usd'::text end,
      case when (nullif(x.pair_address,'') is not null) and x.buys_m5 >= 0 then 'buys_m5'::text end,
      case when (nullif(x.pair_address,'') is not null) and x.sells_m5 >= 0 then 'sells_m5'::text end,
      case when (nullif(x.pair_address,'') is not null or 'change_m5_pct' = any(coalesce(x.market_observed_fields,'{}'::text[]))) and x.change_m5_pct is not null then 'change_m5_pct'::text end
    ], null),
    case when (nullif(x.pair_address,'') is not null) and x.liquidity_usd >= 0 then least(coalesce(x.liquidity_observed_at,now()),now()) end
  from jsonb_to_recordset(p_rows) as x(
    mint text, token_name text, token_symbol text, pair_address text, dex_id text,
    quote_mint text, price_usd numeric, liquidity_usd numeric, volume_m5_usd numeric,
    volume_h1_usd numeric, buys_m5 integer, sells_m5 integer, change_m5_pct numeric,
    market_cap_usd numeric, source_keys text[], source_details jsonb, source_mentions integer,
    market_observed_fields text[], liquidity_observed_at timestamptz
  )
  where x.mint ~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'
  order by x.mint
  on conflict (mint) do update set
    token_name = coalesce(excluded.token_name, current.token_name),
    token_symbol = coalesce(excluded.token_symbol, current.token_symbol),
    pair_address = coalesce(excluded.pair_address, current.pair_address),
    dex_id = case when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then excluded.dex_id else coalesce(excluded.dex_id, current.dex_id) end,
    quote_mint = case when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then excluded.quote_mint else coalesce(excluded.quote_mint, current.quote_mint) end,
    price_usd = case when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then excluded.price_usd else coalesce(excluded.price_usd, current.price_usd) end,
    liquidity_usd = case
      when excluded.liquidity_observed_at is not null and ((excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address) or current.liquidity_observed_at is null or excluded.liquidity_observed_at >= current.liquidity_observed_at) then excluded.liquidity_usd
      when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then 0
      else current.liquidity_usd end,
    volume_m5_usd = case when 'volume_m5_usd' = any(excluded.market_observed_fields) then excluded.volume_m5_usd
      when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then 0 else current.volume_m5_usd end,
    volume_h1_usd = case when 'volume_h1_usd' = any(excluded.market_observed_fields) then excluded.volume_h1_usd
      when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then 0 else current.volume_h1_usd end,
    buys_m5 = case when 'buys_m5' = any(excluded.market_observed_fields) then excluded.buys_m5
      when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then 0 else current.buys_m5 end,
    sells_m5 = case when 'sells_m5' = any(excluded.market_observed_fields) then excluded.sells_m5
      when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then 0 else current.sells_m5 end,
    change_m5_pct = case when 'change_m5_pct' = any(excluded.market_observed_fields) then excluded.change_m5_pct
      when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then 0 else current.change_m5_pct end,
    liquidity_observed_at = case
      when excluded.liquidity_observed_at is not null and ((excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address) or current.liquidity_observed_at is null or excluded.liquidity_observed_at >= current.liquidity_observed_at) then excluded.liquidity_observed_at
      when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then null
      else current.liquidity_observed_at end,
    market_observed_fields = case when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then excluded.market_observed_fields
      else array(select distinct field from unnest(current.market_observed_fields || excluded.market_observed_fields) field order by field) end,
    market_cap_usd = coalesce(excluded.market_cap_usd, current.market_cap_usd),
    source_keys = (select array_agg(distinct s order by s) from unnest(current.source_keys || excluded.source_keys) s),
    source_details = sniper.merge_discovery_source_details(current.source_details,excluded.source_details),
    source_mentions = greatest(current.source_mentions, excluded.source_mentions),
    last_seen_at = now(),
    updated_at = now()
  WHERE current.last_seen_at < now() - interval '10 seconds'
     OR current.token_name IS DISTINCT FROM coalesce(excluded.token_name, current.token_name)
     OR current.token_symbol IS DISTINCT FROM coalesce(excluded.token_symbol, current.token_symbol)
     OR current.pair_address IS DISTINCT FROM coalesce(excluded.pair_address, current.pair_address)
     OR current.dex_id IS DISTINCT FROM CASE
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN excluded.dex_id ELSE coalesce(excluded.dex_id, current.dex_id) END
     OR current.quote_mint IS DISTINCT FROM CASE
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN excluded.quote_mint ELSE coalesce(excluded.quote_mint, current.quote_mint) END
     OR current.price_usd IS DISTINCT FROM CASE
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN excluded.price_usd ELSE coalesce(excluded.price_usd, current.price_usd) END
     OR current.liquidity_usd IS DISTINCT FROM CASE
          WHEN excluded.liquidity_observed_at IS NOT NULL AND (
            (excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address)
            OR current.liquidity_observed_at IS NULL
            OR excluded.liquidity_observed_at >= current.liquidity_observed_at
          ) THEN excluded.liquidity_usd
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN 0 ELSE current.liquidity_usd END
     OR current.volume_m5_usd IS DISTINCT FROM CASE
          WHEN 'volume_m5_usd' = any(excluded.market_observed_fields) THEN excluded.volume_m5_usd
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN 0 ELSE current.volume_m5_usd END
     OR current.volume_h1_usd IS DISTINCT FROM CASE
          WHEN 'volume_h1_usd' = any(excluded.market_observed_fields) THEN excluded.volume_h1_usd
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN 0 ELSE current.volume_h1_usd END
     OR current.buys_m5 IS DISTINCT FROM CASE
          WHEN 'buys_m5' = any(excluded.market_observed_fields) THEN excluded.buys_m5
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN 0 ELSE current.buys_m5 END
     OR current.sells_m5 IS DISTINCT FROM CASE
          WHEN 'sells_m5' = any(excluded.market_observed_fields) THEN excluded.sells_m5
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN 0 ELSE current.sells_m5 END
     OR current.change_m5_pct IS DISTINCT FROM CASE
          WHEN 'change_m5_pct' = any(excluded.market_observed_fields) THEN excluded.change_m5_pct
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN 0 ELSE current.change_m5_pct END
     OR current.liquidity_observed_at IS DISTINCT FROM CASE
          WHEN excluded.liquidity_observed_at IS NOT NULL AND (
            (excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address)
            OR current.liquidity_observed_at IS NULL
            OR excluded.liquidity_observed_at >= current.liquidity_observed_at
          ) THEN excluded.liquidity_observed_at
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN NULL ELSE current.liquidity_observed_at END
     OR current.market_observed_fields IS DISTINCT FROM CASE
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN excluded.market_observed_fields
          ELSE array(
            SELECT DISTINCT field
            FROM unnest(current.market_observed_fields || excluded.market_observed_fields) field
            ORDER BY field
          ) END
     OR current.market_cap_usd IS DISTINCT FROM coalesce(excluded.market_cap_usd, current.market_cap_usd)
     OR current.source_keys IS DISTINCT FROM (
          SELECT array_agg(DISTINCT source_key ORDER BY source_key)
          FROM unnest(current.source_keys || excluded.source_keys) source_key
        )
     OR current.source_details IS DISTINCT FROM sniper.merge_discovery_source_details(current.source_details,excluded.source_details)
     OR current.source_mentions IS DISTINCT FROM greatest(current.source_mentions, excluded.source_mentions);
  get diagnostics v_count = row_count;
  return v_count;
end;
$function$
$after$ THEN RETURN; END IF;
  IF v IS DISTINCT FROM $before$CREATE OR REPLACE FUNCTION public.sniper_discovery_upsert_batch(p_rows jsonb)
 RETURNS integer
 LANGUAGE plpgsql
 SET search_path TO 'public', 'pg_temp'
AS $function$
declare
  v_count integer := 0;
begin
  PERFORM pg_catalog.pg_advisory_xact_lock_shared(83204926::bigint);
  if jsonb_typeof(p_rows) <> 'array' or jsonb_array_length(p_rows) > 250 then
    raise exception 'invalid_discovery_batch';
  end if;
  insert into public.sniper_discovery_candidates as current (
    mint, token_name, token_symbol, pair_address, dex_id, quote_mint,
    price_usd, liquidity_usd, volume_m5_usd, volume_h1_usd,
    buys_m5, sells_m5, change_m5_pct, market_cap_usd,
    source_keys, source_details, source_mentions, last_seen_at, updated_at,
    market_observed_fields, liquidity_observed_at
  )
  select
    x.mint, left(x.token_name, 96), left(x.token_symbol, 24),
    nullif(left(x.pair_address, 128),''), nullif(left(x.dex_id, 48),''), nullif(left(x.quote_mint, 64),''),
    x.price_usd, greatest(coalesce(x.liquidity_usd,0),0),
    greatest(coalesce(x.volume_m5_usd,0),0), greatest(coalesce(x.volume_h1_usd,0),0),
    greatest(coalesce(x.buys_m5,0),0), greatest(coalesce(x.sells_m5,0),0),
    coalesce(x.change_m5_pct,0), x.market_cap_usd,
    coalesce(x.source_keys, '{}'), coalesce(x.source_details, '{}'::jsonb),
    greatest(coalesce(x.source_mentions,0),0), now(), now(),
    array_remove(array[
      case when (nullif(x.pair_address,'') is not null) and x.liquidity_usd >= 0 then 'liquidity_usd'::text end,
      case when (nullif(x.pair_address,'') is not null or 'volume_m5_usd' = any(coalesce(x.market_observed_fields,'{}'::text[]))) and x.volume_m5_usd >= 0 then 'volume_m5_usd'::text end,
      case when (nullif(x.pair_address,'') is not null) and x.volume_h1_usd >= 0 then 'volume_h1_usd'::text end,
      case when (nullif(x.pair_address,'') is not null) and x.buys_m5 >= 0 then 'buys_m5'::text end,
      case when (nullif(x.pair_address,'') is not null) and x.sells_m5 >= 0 then 'sells_m5'::text end,
      case when (nullif(x.pair_address,'') is not null or 'change_m5_pct' = any(coalesce(x.market_observed_fields,'{}'::text[]))) and x.change_m5_pct is not null then 'change_m5_pct'::text end
    ], null),
    case when (nullif(x.pair_address,'') is not null) and x.liquidity_usd >= 0 then least(coalesce(x.liquidity_observed_at,now()),now()) end
  from jsonb_to_recordset(p_rows) as x(
    mint text, token_name text, token_symbol text, pair_address text, dex_id text,
    quote_mint text, price_usd numeric, liquidity_usd numeric, volume_m5_usd numeric,
    volume_h1_usd numeric, buys_m5 integer, sells_m5 integer, change_m5_pct numeric,
    market_cap_usd numeric, source_keys text[], source_details jsonb, source_mentions integer,
    market_observed_fields text[], liquidity_observed_at timestamptz
  )
  where x.mint ~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'
  order by x.mint
  on conflict (mint) do update set
    token_name = coalesce(excluded.token_name, current.token_name),
    token_symbol = coalesce(excluded.token_symbol, current.token_symbol),
    pair_address = coalesce(excluded.pair_address, current.pair_address),
    dex_id = case when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then excluded.dex_id else coalesce(excluded.dex_id, current.dex_id) end,
    quote_mint = case when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then excluded.quote_mint else coalesce(excluded.quote_mint, current.quote_mint) end,
    price_usd = case when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then excluded.price_usd else coalesce(excluded.price_usd, current.price_usd) end,
    liquidity_usd = case
      when excluded.liquidity_observed_at is not null and ((excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address) or current.liquidity_observed_at is null or excluded.liquidity_observed_at >= current.liquidity_observed_at) then excluded.liquidity_usd
      when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then 0
      else current.liquidity_usd end,
    volume_m5_usd = case when 'volume_m5_usd' = any(excluded.market_observed_fields) then excluded.volume_m5_usd
      when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then 0 else current.volume_m5_usd end,
    volume_h1_usd = case when 'volume_h1_usd' = any(excluded.market_observed_fields) then excluded.volume_h1_usd
      when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then 0 else current.volume_h1_usd end,
    buys_m5 = case when 'buys_m5' = any(excluded.market_observed_fields) then excluded.buys_m5
      when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then 0 else current.buys_m5 end,
    sells_m5 = case when 'sells_m5' = any(excluded.market_observed_fields) then excluded.sells_m5
      when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then 0 else current.sells_m5 end,
    change_m5_pct = case when 'change_m5_pct' = any(excluded.market_observed_fields) then excluded.change_m5_pct
      when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then 0 else current.change_m5_pct end,
    liquidity_observed_at = case
      when excluded.liquidity_observed_at is not null and ((excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address) or current.liquidity_observed_at is null or excluded.liquidity_observed_at >= current.liquidity_observed_at) then excluded.liquidity_observed_at
      when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then null
      else current.liquidity_observed_at end,
    market_observed_fields = case when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then excluded.market_observed_fields
      else array(select distinct field from unnest(current.market_observed_fields || excluded.market_observed_fields) field order by field) end,
    market_cap_usd = coalesce(excluded.market_cap_usd, current.market_cap_usd),
    source_keys = (select array_agg(distinct s order by s) from unnest(current.source_keys || excluded.source_keys) s),
    source_details = current.source_details || excluded.source_details,
    source_mentions = greatest(current.source_mentions, excluded.source_mentions),
    last_seen_at = now(),
    updated_at = now()
  WHERE current.last_seen_at < now() - interval '10 seconds'
     OR current.token_name IS DISTINCT FROM coalesce(excluded.token_name, current.token_name)
     OR current.token_symbol IS DISTINCT FROM coalesce(excluded.token_symbol, current.token_symbol)
     OR current.pair_address IS DISTINCT FROM coalesce(excluded.pair_address, current.pair_address)
     OR current.dex_id IS DISTINCT FROM CASE
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN excluded.dex_id ELSE coalesce(excluded.dex_id, current.dex_id) END
     OR current.quote_mint IS DISTINCT FROM CASE
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN excluded.quote_mint ELSE coalesce(excluded.quote_mint, current.quote_mint) END
     OR current.price_usd IS DISTINCT FROM CASE
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN excluded.price_usd ELSE coalesce(excluded.price_usd, current.price_usd) END
     OR current.liquidity_usd IS DISTINCT FROM CASE
          WHEN excluded.liquidity_observed_at IS NOT NULL AND (
            (excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address)
            OR current.liquidity_observed_at IS NULL
            OR excluded.liquidity_observed_at >= current.liquidity_observed_at
          ) THEN excluded.liquidity_usd
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN 0 ELSE current.liquidity_usd END
     OR current.volume_m5_usd IS DISTINCT FROM CASE
          WHEN 'volume_m5_usd' = any(excluded.market_observed_fields) THEN excluded.volume_m5_usd
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN 0 ELSE current.volume_m5_usd END
     OR current.volume_h1_usd IS DISTINCT FROM CASE
          WHEN 'volume_h1_usd' = any(excluded.market_observed_fields) THEN excluded.volume_h1_usd
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN 0 ELSE current.volume_h1_usd END
     OR current.buys_m5 IS DISTINCT FROM CASE
          WHEN 'buys_m5' = any(excluded.market_observed_fields) THEN excluded.buys_m5
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN 0 ELSE current.buys_m5 END
     OR current.sells_m5 IS DISTINCT FROM CASE
          WHEN 'sells_m5' = any(excluded.market_observed_fields) THEN excluded.sells_m5
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN 0 ELSE current.sells_m5 END
     OR current.change_m5_pct IS DISTINCT FROM CASE
          WHEN 'change_m5_pct' = any(excluded.market_observed_fields) THEN excluded.change_m5_pct
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN 0 ELSE current.change_m5_pct END
     OR current.liquidity_observed_at IS DISTINCT FROM CASE
          WHEN excluded.liquidity_observed_at IS NOT NULL AND (
            (excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address)
            OR current.liquidity_observed_at IS NULL
            OR excluded.liquidity_observed_at >= current.liquidity_observed_at
          ) THEN excluded.liquidity_observed_at
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN NULL ELSE current.liquidity_observed_at END
     OR current.market_observed_fields IS DISTINCT FROM CASE
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN excluded.market_observed_fields
          ELSE array(
            SELECT DISTINCT field
            FROM unnest(current.market_observed_fields || excluded.market_observed_fields) field
            ORDER BY field
          ) END
     OR current.market_cap_usd IS DISTINCT FROM coalesce(excluded.market_cap_usd, current.market_cap_usd)
     OR current.source_keys IS DISTINCT FROM (
          SELECT array_agg(DISTINCT source_key ORDER BY source_key)
          FROM unnest(current.source_keys || excluded.source_keys) source_key
        )
     OR current.source_details IS DISTINCT FROM (current.source_details || excluded.source_details)
     OR current.source_mentions IS DISTINCT FROM greatest(current.source_mentions, excluded.source_mentions);
  get diagnostics v_count = row_count;
  return v_count;
end;
$function$
$before$ THEN
    RAISE EXCEPTION 'Definition drift: public.sniper_discovery_upsert_batch(jsonb); refusing to overwrite concurrent changes';
  END IF;
  EXECUTE $after$CREATE OR REPLACE FUNCTION public.sniper_discovery_upsert_batch(p_rows jsonb)
 RETURNS integer
 LANGUAGE plpgsql
 SET search_path TO 'public', 'pg_temp'
AS $function$
declare
  v_count integer := 0;
begin
  PERFORM pg_catalog.pg_advisory_xact_lock_shared(83204926::bigint);
  if jsonb_typeof(p_rows) <> 'array' or jsonb_array_length(p_rows) > 250 then
    raise exception 'invalid_discovery_batch';
  end if;
  insert into public.sniper_discovery_candidates as current (
    mint, token_name, token_symbol, pair_address, dex_id, quote_mint,
    price_usd, liquidity_usd, volume_m5_usd, volume_h1_usd,
    buys_m5, sells_m5, change_m5_pct, market_cap_usd,
    source_keys, source_details, source_mentions, last_seen_at, updated_at,
    market_observed_fields, liquidity_observed_at
  )
  select
    x.mint, left(x.token_name, 96), left(x.token_symbol, 24),
    nullif(left(x.pair_address, 128),''), nullif(left(x.dex_id, 48),''), nullif(left(x.quote_mint, 64),''),
    x.price_usd, greatest(coalesce(x.liquidity_usd,0),0),
    greatest(coalesce(x.volume_m5_usd,0),0), greatest(coalesce(x.volume_h1_usd,0),0),
    greatest(coalesce(x.buys_m5,0),0), greatest(coalesce(x.sells_m5,0),0),
    coalesce(x.change_m5_pct,0), x.market_cap_usd,
    coalesce(x.source_keys, '{}'), sniper.merge_discovery_source_details('{}'::jsonb,x.source_details),
    greatest(coalesce(x.source_mentions,0),0), now(), now(),
    array_remove(array[
      case when (nullif(x.pair_address,'') is not null) and x.liquidity_usd >= 0 then 'liquidity_usd'::text end,
      case when (nullif(x.pair_address,'') is not null or 'volume_m5_usd' = any(coalesce(x.market_observed_fields,'{}'::text[]))) and x.volume_m5_usd >= 0 then 'volume_m5_usd'::text end,
      case when (nullif(x.pair_address,'') is not null) and x.volume_h1_usd >= 0 then 'volume_h1_usd'::text end,
      case when (nullif(x.pair_address,'') is not null) and x.buys_m5 >= 0 then 'buys_m5'::text end,
      case when (nullif(x.pair_address,'') is not null) and x.sells_m5 >= 0 then 'sells_m5'::text end,
      case when (nullif(x.pair_address,'') is not null or 'change_m5_pct' = any(coalesce(x.market_observed_fields,'{}'::text[]))) and x.change_m5_pct is not null then 'change_m5_pct'::text end
    ], null),
    case when (nullif(x.pair_address,'') is not null) and x.liquidity_usd >= 0 then least(coalesce(x.liquidity_observed_at,now()),now()) end
  from jsonb_to_recordset(p_rows) as x(
    mint text, token_name text, token_symbol text, pair_address text, dex_id text,
    quote_mint text, price_usd numeric, liquidity_usd numeric, volume_m5_usd numeric,
    volume_h1_usd numeric, buys_m5 integer, sells_m5 integer, change_m5_pct numeric,
    market_cap_usd numeric, source_keys text[], source_details jsonb, source_mentions integer,
    market_observed_fields text[], liquidity_observed_at timestamptz
  )
  where x.mint ~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'
  order by x.mint
  on conflict (mint) do update set
    token_name = coalesce(excluded.token_name, current.token_name),
    token_symbol = coalesce(excluded.token_symbol, current.token_symbol),
    pair_address = coalesce(excluded.pair_address, current.pair_address),
    dex_id = case when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then excluded.dex_id else coalesce(excluded.dex_id, current.dex_id) end,
    quote_mint = case when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then excluded.quote_mint else coalesce(excluded.quote_mint, current.quote_mint) end,
    price_usd = case when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then excluded.price_usd else coalesce(excluded.price_usd, current.price_usd) end,
    liquidity_usd = case
      when excluded.liquidity_observed_at is not null and ((excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address) or current.liquidity_observed_at is null or excluded.liquidity_observed_at >= current.liquidity_observed_at) then excluded.liquidity_usd
      when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then 0
      else current.liquidity_usd end,
    volume_m5_usd = case when 'volume_m5_usd' = any(excluded.market_observed_fields) then excluded.volume_m5_usd
      when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then 0 else current.volume_m5_usd end,
    volume_h1_usd = case when 'volume_h1_usd' = any(excluded.market_observed_fields) then excluded.volume_h1_usd
      when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then 0 else current.volume_h1_usd end,
    buys_m5 = case when 'buys_m5' = any(excluded.market_observed_fields) then excluded.buys_m5
      when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then 0 else current.buys_m5 end,
    sells_m5 = case when 'sells_m5' = any(excluded.market_observed_fields) then excluded.sells_m5
      when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then 0 else current.sells_m5 end,
    change_m5_pct = case when 'change_m5_pct' = any(excluded.market_observed_fields) then excluded.change_m5_pct
      when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then 0 else current.change_m5_pct end,
    liquidity_observed_at = case
      when excluded.liquidity_observed_at is not null and ((excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address) or current.liquidity_observed_at is null or excluded.liquidity_observed_at >= current.liquidity_observed_at) then excluded.liquidity_observed_at
      when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then null
      else current.liquidity_observed_at end,
    market_observed_fields = case when excluded.pair_address is not null and excluded.pair_address is distinct from current.pair_address then excluded.market_observed_fields
      else array(select distinct field from unnest(current.market_observed_fields || excluded.market_observed_fields) field order by field) end,
    market_cap_usd = coalesce(excluded.market_cap_usd, current.market_cap_usd),
    source_keys = (select array_agg(distinct s order by s) from unnest(current.source_keys || excluded.source_keys) s),
    source_details = sniper.merge_discovery_source_details(current.source_details,excluded.source_details),
    source_mentions = greatest(current.source_mentions, excluded.source_mentions),
    last_seen_at = now(),
    updated_at = now()
  WHERE current.last_seen_at < now() - interval '10 seconds'
     OR current.token_name IS DISTINCT FROM coalesce(excluded.token_name, current.token_name)
     OR current.token_symbol IS DISTINCT FROM coalesce(excluded.token_symbol, current.token_symbol)
     OR current.pair_address IS DISTINCT FROM coalesce(excluded.pair_address, current.pair_address)
     OR current.dex_id IS DISTINCT FROM CASE
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN excluded.dex_id ELSE coalesce(excluded.dex_id, current.dex_id) END
     OR current.quote_mint IS DISTINCT FROM CASE
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN excluded.quote_mint ELSE coalesce(excluded.quote_mint, current.quote_mint) END
     OR current.price_usd IS DISTINCT FROM CASE
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN excluded.price_usd ELSE coalesce(excluded.price_usd, current.price_usd) END
     OR current.liquidity_usd IS DISTINCT FROM CASE
          WHEN excluded.liquidity_observed_at IS NOT NULL AND (
            (excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address)
            OR current.liquidity_observed_at IS NULL
            OR excluded.liquidity_observed_at >= current.liquidity_observed_at
          ) THEN excluded.liquidity_usd
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN 0 ELSE current.liquidity_usd END
     OR current.volume_m5_usd IS DISTINCT FROM CASE
          WHEN 'volume_m5_usd' = any(excluded.market_observed_fields) THEN excluded.volume_m5_usd
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN 0 ELSE current.volume_m5_usd END
     OR current.volume_h1_usd IS DISTINCT FROM CASE
          WHEN 'volume_h1_usd' = any(excluded.market_observed_fields) THEN excluded.volume_h1_usd
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN 0 ELSE current.volume_h1_usd END
     OR current.buys_m5 IS DISTINCT FROM CASE
          WHEN 'buys_m5' = any(excluded.market_observed_fields) THEN excluded.buys_m5
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN 0 ELSE current.buys_m5 END
     OR current.sells_m5 IS DISTINCT FROM CASE
          WHEN 'sells_m5' = any(excluded.market_observed_fields) THEN excluded.sells_m5
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN 0 ELSE current.sells_m5 END
     OR current.change_m5_pct IS DISTINCT FROM CASE
          WHEN 'change_m5_pct' = any(excluded.market_observed_fields) THEN excluded.change_m5_pct
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN 0 ELSE current.change_m5_pct END
     OR current.liquidity_observed_at IS DISTINCT FROM CASE
          WHEN excluded.liquidity_observed_at IS NOT NULL AND (
            (excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address)
            OR current.liquidity_observed_at IS NULL
            OR excluded.liquidity_observed_at >= current.liquidity_observed_at
          ) THEN excluded.liquidity_observed_at
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN NULL ELSE current.liquidity_observed_at END
     OR current.market_observed_fields IS DISTINCT FROM CASE
          WHEN excluded.pair_address IS NOT NULL AND excluded.pair_address IS DISTINCT FROM current.pair_address
          THEN excluded.market_observed_fields
          ELSE array(
            SELECT DISTINCT field
            FROM unnest(current.market_observed_fields || excluded.market_observed_fields) field
            ORDER BY field
          ) END
     OR current.market_cap_usd IS DISTINCT FROM coalesce(excluded.market_cap_usd, current.market_cap_usd)
     OR current.source_keys IS DISTINCT FROM (
          SELECT array_agg(DISTINCT source_key ORDER BY source_key)
          FROM unnest(current.source_keys || excluded.source_keys) source_key
        )
     OR current.source_details IS DISTINCT FROM sniper.merge_discovery_source_details(current.source_details,excluded.source_details)
     OR current.source_mentions IS DISTINCT FROM greatest(current.source_mentions, excluded.source_mentions);
  get diagnostics v_count = row_count;
  return v_count;
end;
$function$
$after$;
END;
$patch$;
-- Validate read-only paths and both attribution/fallback contracts inside the migration.
DO $smoke$
DECLARE q text; checked integer;
BEGIN
  IF (public.sniper_live_engine_health()->>'ready') IS DISTINCT FROM 'true' THEN
    RAISE EXCEPTION 'Live health failed after candidate changes';
  END IF;
  SELECT count(*) INTO checked FROM public.sniper_live_dex_discovery_watch_targets();
  IF checked>4 THEN RAISE EXCEPTION 'DEX watch budget violated'; END IF;
  PERFORM count(*) FROM public.sniper_live_entry_candidates_mux_v2();
  IF (sniper.merge_discovery_source_details(
    '{"gmgn_cto":{"source_message_at":"2026-01-02T00:00:00+00:00","id":2}}',
    '{"gmgn_cto":{"source_message_at":"2026-01-01T00:00:00+00:00","id":1}}'
  )->'gmgn_cto'->>'id') IS DISTINCT FROM '2' THEN
    RAISE EXCEPTION 'Source chronology failed';
  END IF;
  -- Test ordering on a six-candidate batch (all have sufficient free slots).
  -- The oldest, strongest candidate must remain in the global top four.
  IF NOT EXISTS (
    SELECT 1 FROM (
      SELECT r.id FROM (VALUES (1,6,1.0,2.0,0.2,0.0,1),(2,2,0.2,0.6,0.4,0.1,6),
        (3,2,0.2,0.7,0.4,0.1,5),(4,3,0.3,0.8,0.4,0.1,4),
        (5,3,0.4,0.9,0.4,0.1,3),(6,2,0.2,0.5,0.4,0.1,2))
        r(id,independent_buyers_5s,independent_buy_sol_3s,independent_buy_sol_5s,top_wallet_share,sell_sol_5s,received_at)
      ORDER BY r.independent_buyers_5s DESC NULLS LAST,r.independent_buy_sol_3s DESC NULLS LAST,
        r.independent_buy_sol_5s DESC NULLS LAST,r.top_wallet_share ASC NULLS LAST,
        r.sell_sol_5s ASC NULLS LAST,r.received_at DESC,r.id DESC LIMIT 4
    ) chosen WHERE chosen.id=1
  ) THEN RAISE EXCEPTION 'Pre-Launch global quality order failed'; END IF;
  -- Parse/plan the actual claim statement, without executing INSERT or touching claims.
  SELECT pg_catalog.pg_get_functiondef('public.sniper_pre_launch_ready_targets(integer)'::regprocedure) INTO q;
  q := pg_catalog.split_part(pg_catalog.split_part(q,'RETURN QUERY',2),'END;',1);
  q := pg_catalog.replace(q,'coalesce(p_limit,4)','coalesce(4,4)');
  EXECUTE 'EXPLAIN (COSTS OFF) ' || q;
END;
$smoke$;
NOTIFY pgrst, 'reload schema';
