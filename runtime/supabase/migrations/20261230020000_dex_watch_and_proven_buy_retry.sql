-- Bounded DEX watch rotation and one durable retry after proven non-relay.
-- The existing account row lock, market checks, slots, lot, and execution checks remain authoritative.
BEGIN;
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '30s';

ALTER TABLE sniper.dex_entry_orders
  ADD COLUMN IF NOT EXISTS attempt_no smallint NOT NULL DEFAULT 1;
DO $constraint$
BEGIN
 IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid='sniper.dex_entry_orders'::regclass AND conname='dex_entry_orders_attempt_no_check') THEN
   ALTER TABLE sniper.dex_entry_orders ADD CONSTRAINT dex_entry_orders_attempt_no_check CHECK (attempt_no IN (1,2));
 END IF;
 IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid='sniper.dex_entry_orders'::regclass AND conname='dex_entry_orders_cycle_attempt_key') THEN
   ALTER TABLE sniper.dex_entry_orders ADD CONSTRAINT dex_entry_orders_cycle_attempt_key UNIQUE (telegram_id,mint,cycle_at,attempt_no);
 END IF;
 ALTER TABLE sniper.dex_entry_orders DROP CONSTRAINT IF EXISTS dex_entry_orders_telegram_id_mint_cycle_at_key;
END;
$constraint$;

-- Only these exact executor errors are audited as pre-relay. A broadcast
-- claim is NOT proof of send, but absence of a signature alone is NOT proof
-- of non-send. Do not authorize old generic builder errors or any unknown.
CREATE OR REPLACE FUNCTION sniper.buy_failure_proven_not_sent(o sniper.live_orders)
RETURNS boolean LANGUAGE sql STABLE SET search_path TO ''
AS $safe$
  SELECT coalesce(o.side='buy' AND o.status='failed'
    AND o.signature IS NULL AND o.submitted_at IS NULL AND o.confirmed_at IS NULL
    AND o.unknown_reconciled_at IS NULL AND o.fill_reconciled_at IS NULL
    AND o.error_code IN ('jupiter_buy_reference_price_rejected',
                         'jupiter_dex_round_trip_too_expensive',
                         'buy_prebroadcast_build_failed')
    AND NOT EXISTS (SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id),false);
$safe$;
REVOKE ALL ON FUNCTION sniper.buy_failure_proven_not_sent(sniper.live_orders) FROM PUBLIC, anon, authenticated, service_role;

-- Prevent fallback from Boost into DEX (or vice versa) after a potentially
-- relayed BUY. A failed status alone is not a reconciliation result.
CREATE OR REPLACE FUNCTION sniper.buy_has_ambiguous_failure(p_user bigint,p_mint text)
RETURNS boolean LANGUAGE sql STABLE SET search_path TO ''
AS $safe$
 SELECT EXISTS (
   SELECT 1 FROM sniper.live_orders o
   WHERE o.telegram_id=p_user AND o.mint=p_mint AND o.side='buy' AND o.status='failed'
     AND (o.signature IS NOT NULL OR o.broadcast_started_at IS NOT NULL OR o.submitted_at IS NOT NULL
          OR o.confirmed_at IS NOT NULL OR o.unknown_reconciled_at IS NOT NULL OR o.fill_reconciled_at IS NOT NULL
          OR EXISTS(SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id)
          OR o.error_code IN ('execution_outcome_unknown','order_ledger_update_failed','database_unavailable_after_claim'))
     AND NOT sniper.buy_failure_proven_not_sent(o)
 );
$safe$;
REVOKE ALL ON FUNCTION sniper.buy_has_ambiguous_failure(bigint,text) FROM PUBLIC, anon, authenticated, service_role;

CREATE OR REPLACE FUNCTION sniper.dex_cycle_can_prepare(p_user bigint,p_mint text,p_cycle timestamptz)
RETURNS boolean LANGUAGE sql STABLE SET search_path TO ''
AS $safe$
 SELECT count(*)=0 OR
   (count(*)=1 AND coalesce(bool_and(r.attempt_no=1
      AND sniper.buy_failure_proven_not_sent(o)
      AND o.updated_at <= pg_catalog.now()-interval '8 seconds'),false))
 FROM sniper.dex_entry_orders r
 LEFT JOIN sniper.live_orders o ON o.id=r.order_id
 WHERE r.telegram_id=p_user AND r.mint=p_mint AND r.cycle_at=p_cycle;
$safe$;
REVOKE ALL ON FUNCTION sniper.dex_cycle_can_prepare(bigint,text,timestamptz) FROM PUBLIC, anon, authenticated, service_role;

CREATE OR REPLACE FUNCTION sniper.boost_buy_retry_blocked(p_user bigint,p_mint text)
RETURNS boolean LANGUAGE sql STABLE SET search_path TO ''
AS $safe$
 SELECT sniper.buy_has_ambiguous_failure(p_user,p_mint) OR EXISTS (
   SELECT 1 FROM sniper.live_orders o
   WHERE o.telegram_id=p_user AND o.mint=p_mint AND o.side='buy' AND o.status='failed'
     AND sniper.buy_failure_proven_not_sent(o) AND o.updated_at > pg_catalog.now()-interval '15 seconds'
 ) OR EXISTS (
   SELECT 1 FROM sniper.live_orders original
   JOIN sniper.live_orders retry
     ON retry.client_order_id=pg_catalog.md5('sniper-boost-safe-retry:' || original.client_order_id::text)::uuid
     AND retry.telegram_id=original.telegram_id AND retry.mint=original.mint AND retry.side='buy'
   WHERE original.telegram_id=p_user AND original.mint=p_mint AND original.side='buy'
     AND original.status='failed' AND retry.status='failed'
     AND NOT EXISTS (
       SELECT 1 FROM sniper.live_orders later
       WHERE later.telegram_id=p_user AND later.mint=p_mint AND later.side='buy'
         AND later.status='confirmed' AND later.created_at>retry.created_at
     )
 );
$safe$;
REVOKE ALL ON FUNCTION sniper.boost_buy_retry_blocked(bigint,text) FROM PUBLIC, anon, authenticated, service_role;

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
 ORDER BY d.observed_at DESC,d.volume_h1_usd DESC,d.mint LIMIT 24;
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
ORDER BY CASE WHEN coalesce(d.market_cap_usd,d.trade_market_cap_usd) BETWEEN 100000 AND 150000 THEN 0 ELSE 1 END,
         d.last_at DESC,d.buy_sol-d.sell_sol DESC,d.mint
LIMIT 50;
$function$;
CREATE OR REPLACE FUNCTION sniper.mux_boost_candidates(p_capacity_users bigint[])
 RETURNS TABLE(telegram_id bigint, mint text, launch_at timestamp with time zone, entry_at timestamp with time zone, entry_price_sol numeric, entry_trader text, max_trade_sol numeric, max_slippage_bps integer)
 LANGUAGE sql
 SET search_path TO ''
AS $function$
WITH source_candidates AS MATERIALIZED (
  SELECT c.mint, c.first_seen_at, c.last_seen_at, c.liquidity_observed_at, c.source_keys,
         l.event_at AS launch_event, l.is_mayhem
  FROM public.sniper_discovery_candidates c
  LEFT JOIN sniper.launches l ON l.mint = c.mint
  WHERE c.liquidity_usd >= 100
    -- Alerts alone are not a buy signal; require recently observed market activity.
    AND c.market_observed_fields @> ARRAY['buys_m5','sells_m5','change_m5_pct','volume_m5_usd']::text[]
    AND c.buys_m5>=2 AND c.sells_m5>=0 AND c.buys_m5>c.sells_m5
    AND c.change_m5_pct>=0 AND c.volume_m5_usd>0
    -- An alert is not proof of current liquidity. Use the same age window
    -- as the source candidate, including when a recent verified value was cached.
    AND c.liquidity_observed_at BETWEEN pg_catalog.now() - interval '180 seconds'
                                   AND pg_catalog.now() + interval '5 seconds'
    AND c.last_seen_at BETWEEN pg_catalog.now() - interval '180 seconds'
                           AND pg_catalog.now() + interval '5 seconds'
    AND NOT (
      EXISTS (
        SELECT 1 FROM pg_catalog.unnest(c.source_keys) AS dsk(source_key)
        JOIN public.sniper_smart_money_source_settings cfg ON cfg.singleton IS TRUE
        WHERE dsk.source_key IN ('dexscreener_active','geckoterminal_new_pools')
          AND cfg.discovery_sources #>> '{dex_selection,enabled}' = 'true'
          AND cfg.discovery_sources #>> ARRAY['dex_selection','sources',dsk.source_key] = 'true'
          AND CASE
            WHEN pg_catalog.pg_input_is_valid(NULLIF(c.source_details -> dsk.source_key ->> 'last_observed_at',''), 'timestamptz')
            THEN (c.source_details -> dsk.source_key ->> 'last_observed_at')::timestamptz BETWEEN pg_catalog.now()-interval '180 seconds' AND pg_catalog.now()+interval '5 seconds'
            WHEN pg_catalog.pg_input_is_valid(NULLIF(c.source_details -> dsk.source_key ->> 'observed_at',''), 'timestamptz')
            THEN (c.source_details -> dsk.source_key ->> 'observed_at')::timestamptz BETWEEN pg_catalog.now()-interval '180 seconds' AND pg_catalog.now()+interval '5 seconds'
            ELSE false END
      )
      AND NOT EXISTS (
        SELECT 1 FROM pg_catalog.unnest(c.source_keys) AS bsk(source_key)
        WHERE bsk.source_key = ANY (ARRAY['dex_latest_boost','dex_top_boost','dex_latest_ads']::text[])
          AND CASE
            WHEN pg_catalog.pg_input_is_valid(NULLIF(c.source_details -> bsk.source_key ->> 'last_observed_at',''), 'timestamptz')
            THEN (c.source_details -> bsk.source_key ->> 'last_observed_at')::timestamptz BETWEEN pg_catalog.now()-interval '180 seconds' AND pg_catalog.now()+interval '5 seconds'
            WHEN pg_catalog.pg_input_is_valid(NULLIF(c.source_details -> bsk.source_key ->> 'observed_at',''), 'timestamptz')
            THEN (c.source_details -> bsk.source_key ->> 'observed_at')::timestamptz BETWEEN pg_catalog.now()-interval '180 seconds' AND pg_catalog.now()+interval '5 seconds'
            ELSE false END
      )
    )
    AND EXISTS (
      SELECT 1
      FROM pg_catalog.unnest(c.source_keys) AS sk(source_key)
      WHERE (
        sk.source_key = ANY (ARRAY[
          'dex_latest_boost','dex_top_boost','dex_latest_ads'
        ]::text[])
        OR sk.source_key LIKE 'telegram:%'
      )
      AND CASE
        WHEN pg_catalog.pg_input_is_valid(
          NULLIF(COALESCE(c.source_details -> sk.source_key ->> 'last_observed_at', c.source_details -> sk.source_key ->> 'observed_at'), ''),
          'timestamptz'
        )
        THEN (COALESCE(c.source_details -> sk.source_key ->> 'last_observed_at', c.source_details -> sk.source_key ->> 'observed_at'))::timestamptz
             BETWEEN pg_catalog.now() - interval '180 seconds'
                 AND pg_catalog.now() + interval '5 seconds'
        ELSE false
      END
    )
)
SELECT s.telegram_id, c.mint,
       coalesce(c.launch_event, c.first_seen_at),
       least(c.last_seen_at, c.liquidity_observed_at),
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
  AND public.sniper_repeat_buy_allowed(s.telegram_id,c.mint)
  AND NOT sniper.boost_buy_retry_blocked(s.telegram_id,c.mint)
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
  AND CASE WHEN p_capacity_users IS NULL THEN ((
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
  ) < s.max_open_positions) ELSE s.telegram_id=ANY(p_capacity_users) END
ORDER BY c.last_seen_at DESC, c.mint
LIMIT 50;
$function$;
CREATE OR REPLACE FUNCTION public.sniper_live_dex_order_prepare(p_telegram_id bigint, p_client_order_id uuid, p_mint text, p_side text, p_amount numeric, p_amount_unit text)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE
  result jsonb;
  cycle timestamptz;
  v_double_lot boolean := false;
  v_attempt smallint := 1;
  v_previous_order_id uuid;
  v_client_order_id uuid := p_client_order_id;
BEGIN
  IF p_side IS DISTINCT FROM 'buy' OR p_amount_unit IS DISTINCT FROM 'sol' THEN
    RAISE EXCEPTION 'invalid_dex_buy_request';
  END IF;

  -- Serialize with every existing Pump/manual order prepare for this account.
  PERFORM 1 FROM sniper.user_settings s WHERE s.telegram_id=p_telegram_id FOR UPDATE;

  -- A DEX candidate must remain DEX-eligible at locked preparation, even
  -- if a separate Boost signal would still qualify.
  IF NOT EXISTS (SELECT 1 FROM public.sniper_live_dex_entry_candidates() d
                 WHERE d.telegram_id=p_telegram_id AND d.mint=p_mint) THEN
    RAISE EXCEPTION 'dex_entry_not_authorized';
  END IF;
  IF NOT public.sniper_live_dex_entry_allowed_v2(p_telegram_id,p_mint,p_amount) THEN
    IF NOT public.sniper_live_exact_gecko_gmgn_cto_double_lot_allowed(
      p_telegram_id,p_mint,p_amount
    ) THEN
      RAISE EXCEPTION 'dex_entry_not_authorized';
    END IF;
    v_double_lot := true;
  END IF;

  SELECT coalesce(max(p.closed_at),'epoch'::timestamptz) INTO cycle
  FROM sniper.positions p
  WHERE p.telegram_id=p_telegram_id AND p.mint=p_mint AND p.status='closed';

  IF sniper.buy_has_ambiguous_failure(p_telegram_id,p_mint)
     OR NOT sniper.dex_cycle_can_prepare(p_telegram_id,p_mint,cycle) THEN
    RAISE EXCEPTION 'dex_cycle_not_safely_retryable';
  END IF;
  SELECT r.order_id INTO v_previous_order_id
  FROM sniper.dex_entry_orders r
  WHERE r.telegram_id=p_telegram_id AND r.mint=p_mint AND r.cycle_at=cycle;
  IF FOUND THEN
    v_attempt := 2;
    v_client_order_id := pg_catalog.md5('sniper-dex-safe-retry:' || v_previous_order_id::text)::uuid;
  END IF;

  -- Never attach another strategy's reused order to the DEX registry.
  IF EXISTS (SELECT 1 FROM sniper.live_orders o WHERE o.client_order_id=v_client_order_id) THEN
    RAISE EXCEPTION 'dex_order_identity_conflict';
  END IF;
  PERFORM pg_catalog.set_config('app.sniper_first_buy_dex_route','on',true);
  IF v_double_lot THEN
    PERFORM pg_catalog.set_config('app.sniper_gecko_gmgn_cto_double_lot_authorized','on',true);
  END IF;

  result := public.sniper_live_order_prepare(
    p_telegram_id,v_client_order_id,p_mint,p_side,p_amount,p_amount_unit
  );
  INSERT INTO sniper.dex_entry_orders(order_id,telegram_id,mint,cycle_at,attempt_no)
  VALUES((result->>'orderId')::uuid,p_telegram_id,p_mint,cycle,v_attempt)
  ON CONFLICT(order_id) DO NOTHING;
  RETURN result;
END;
$function$;
CREATE OR REPLACE FUNCTION public.sniper_live_boost_listing_order_prepare_v2(p_telegram_id bigint, p_client_order_id uuid, p_legacy_client_order_id uuid, p_mint text, p_side text, p_amount numeric, p_amount_unit text)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE
  v_legacy_order sniper.live_orders%rowtype;
  v_effective_client_order_id uuid := p_client_order_id;
  v_current_order sniper.live_orders%rowtype;
BEGIN
  IF p_telegram_id IS NULL OR p_client_order_id IS NULL
     OR p_legacy_client_order_id IS NULL OR p_client_order_id = p_legacy_client_order_id
     OR p_mint IS NULL
     OR p_side IS DISTINCT FROM 'buy' OR p_amount_unit IS DISTINCT FROM 'sol'
     OR p_amount IS NULL OR p_amount <= 0 THEN
    RAISE EXCEPTION 'boost_listing_invalid_order_request';
  END IF;

  -- Serialize Boost preparations for this account with the same row lock
  -- acquired by sniper_live_order_prepare before it checks pending BUYs.
  PERFORM 1
    FROM sniper.user_settings
   WHERE telegram_id = p_telegram_id
   FOR UPDATE;

  SELECT *
    INTO v_legacy_order
    FROM sniper.live_orders
   WHERE client_order_id = p_legacy_client_order_id;

  IF FOUND THEN
    IF v_legacy_order.telegram_id IS DISTINCT FROM p_telegram_id
       OR v_legacy_order.mint IS DISTINCT FROM p_mint
       OR v_legacy_order.side IS DISTINCT FROM 'buy' THEN
      RAISE EXCEPTION 'boost_prior_order_identity_mismatch';
    END IF;

    IF v_legacy_order.status = 'failed' THEN
      IF v_legacy_order.signature IS NOT NULL
         OR v_legacy_order.broadcast_started_at IS NOT NULL
         OR v_legacy_order.submitted_at IS NOT NULL THEN
        IF NOT sniper.buy_failure_proven_not_sent(v_legacy_order) THEN
          RAISE EXCEPTION 'boost_prior_order_execution_ambiguous';
        END IF;
      END IF;
      -- A failed prepared order with no broadcast evidence is safe to replace.
      -- Keep the amount-versioned p_client_order_id.
    ELSIF v_legacy_order.amount = p_amount
       AND v_legacy_order.amount_unit = p_amount_unit THEN
      -- Exact retry: preserve the old key and let the existing order state
      -- decide whether execution may continue or must be reconciled.
      v_effective_client_order_id := p_legacy_client_order_id;
    ELSE
      RAISE EXCEPTION 'boost_prior_order_not_safely_retryable';
    END IF;
  END IF;

  IF sniper.buy_has_ambiguous_failure(p_telegram_id,p_mint) THEN
    RAISE EXCEPTION 'boost_prior_order_execution_ambiguous';
  END IF;

  IF sniper.boost_buy_retry_blocked(p_telegram_id,p_mint) THEN
    RAISE EXCEPTION 'boost_prior_order_not_safely_retryable';
  END IF;
  SELECT * INTO v_current_order FROM sniper.live_orders
    WHERE client_order_id=v_effective_client_order_id;
  IF FOUND AND sniper.buy_failure_proven_not_sent(v_current_order) THEN
    -- One deterministic new order key only; original order remains immutable.
    IF v_current_order.telegram_id IS DISTINCT FROM p_telegram_id
       OR v_current_order.mint IS DISTINCT FROM p_mint
       OR v_current_order.side IS DISTINCT FROM 'buy'
       OR v_current_order.amount IS DISTINCT FROM p_amount
       OR v_current_order.amount_unit IS DISTINCT FROM p_amount_unit THEN
      RAISE EXCEPTION 'boost_prior_order_identity_mismatch';
    END IF;
    v_effective_client_order_id := pg_catalog.md5('sniper-boost-safe-retry:' || v_current_order.client_order_id::text)::uuid;
  END IF;
  RETURN public.sniper_live_boost_listing_order_prepare(
    p_telegram_id, v_effective_client_order_id, p_mint,
    p_side, p_amount, p_amount_unit
  );
END
$function$;

CREATE OR REPLACE FUNCTION public.sniper_live_entry_candidates_mux_v2()
 RETURNS TABLE(telegram_id bigint, mint text, launch_at timestamp with time zone, entry_at timestamp with time zone, entry_price_sol numeric, entry_trader text, max_trade_sol numeric, max_slippage_bps integer, execution_route text, source_keys text[], source_details jsonb)
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
#variable_conflict use_column
DECLARE
  v_capacity_users bigint[];
  v_effective_users bigint[];
  v_has_effective_capacity boolean;
BEGIN
  SELECT s.configured_users,s.effective_users,s.has_effective_capacity
    INTO v_capacity_users,v_effective_users,v_has_effective_capacity
    FROM sniper.mux_capacity_snapshot() s;
  IF NOT coalesce(v_has_effective_capacity,false) THEN
    RETURN;
  END IF;
  RETURN QUERY
WITH dex AS MATERIALIZED (
  SELECT d.*,
         row_number() OVER (ORDER BY d.entry_at DESC, d.mint) AS ordinality
  FROM sniper.mux_dex_candidates(v_effective_users) d
),
pump AS MATERIALIZED (
  SELECT p.*,
         row_number() OVER (ORDER BY p.entry_at DESC, p.mint) AS ordinality
  FROM sniper.mux_pump_candidates(v_capacity_users) p
),
boost_listing AS MATERIALIZED (
  SELECT b.*,
         row_number() OVER (ORDER BY b.entry_at DESC, b.mint) AS ordinality
  FROM sniper.mux_boost_candidates(v_capacity_users) b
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
  WHERE NOT sniper.buy_has_ambiguous_failure(p.telegram_id,p.mint)
    AND NOT EXISTS (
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
        AND COALESCE(raw.detail ->> 'source_message_at', raw.detail ->> 'last_observed_at', raw.detail ->> 'observed_at') IS NOT NULL
        AND COALESCE(raw.detail ->> 'source_message_at', raw.detail ->> 'last_observed_at', raw.detail ->> 'observed_at')
          ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}'
        AND pg_catalog.pg_input_is_valid(
          COALESCE(raw.detail ->> 'source_message_at', raw.detail ->> 'last_observed_at', raw.detail ->> 'observed_at'),
          'timestamp with time zone'
        )
        AND (COALESCE(raw.detail ->> 'source_message_at', raw.detail ->> 'last_observed_at', raw.detail ->> 'observed_at'))::timestamptz
            <= CASE WHEN m.execution_route IN ('boost_listing','jupiter') THEN dcc.last_seen_at ELSE m.entry_at END
      ORDER BY k.source_key
    ) AS source_keys,
    COALESCE((
      SELECT jsonb_object_agg(k.source_key, dcc.source_details -> k.source_key)
      FROM unnest(COALESCE(dcc.source_keys, ARRAY[]::text[])) AS k(source_key)
      JOIN LATERAL (
        SELECT dcc.source_details -> k.source_key AS detail
      ) raw ON true
      WHERE jsonb_typeof(raw.detail) = 'object'
        AND COALESCE(raw.detail ->> 'source_message_at', raw.detail ->> 'last_observed_at', raw.detail ->> 'observed_at') IS NOT NULL
        AND COALESCE(raw.detail ->> 'source_message_at', raw.detail ->> 'last_observed_at', raw.detail ->> 'observed_at')
          ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}'
        AND pg_catalog.pg_input_is_valid(
          COALESCE(raw.detail ->> 'source_message_at', raw.detail ->> 'last_observed_at', raw.detail ->> 'observed_at'),
          'timestamp with time zone'
        )
        AND (COALESCE(raw.detail ->> 'source_message_at', raw.detail ->> 'last_observed_at', raw.detail ->> 'observed_at'))::timestamptz
            <= CASE WHEN m.execution_route IN ('boost_listing','jupiter') THEN dcc.last_seen_at ELSE m.entry_at END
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
$function$;

-- Verify policy with synthetic, non-persisted records, not a live order.
DO $smoke$
DECLARE
 o sniper.live_orders%rowtype;
BEGIN
 o.side:='buy'; o.status:='failed'; o.error_code:='jupiter_dex_round_trip_too_expensive';
 o.broadcast_started_at:=pg_catalog.now();
 IF NOT sniper.buy_failure_proven_not_sent(o) THEN RAISE EXCEPTION 'retry_safe_quote_test_failed'; END IF;
 o.signature:='test_signature';
 IF sniper.buy_failure_proven_not_sent(o) THEN RAISE EXCEPTION 'retry_signed_test_failed'; END IF;
 o.signature:=NULL; o.error_code:='execution_outcome_unknown';
 IF sniper.buy_failure_proven_not_sent(o) THEN RAISE EXCEPTION 'retry_unknown_test_failed'; END IF;
 o.error_code:='pumpportal_transaction_build_failed';
 IF sniper.buy_failure_proven_not_sent(o) THEN RAISE EXCEPTION 'retry_old_generic_builder_test_failed'; END IF;
 o.error_code:='buy_prebroadcast_build_failed'; o.submitted_at:=pg_catalog.now();
 IF sniper.buy_failure_proven_not_sent(o) THEN RAISE EXCEPTION 'retry_submitted_test_failed'; END IF;
 o.submitted_at:=NULL; o.side:='sell';
 IF sniper.buy_failure_proven_not_sent(o) THEN RAISE EXCEPTION 'retry_sell_test_failed'; END IF;
 PERFORM count(*) FROM public.sniper_live_dex_discovery_watch_targets();
 PERFORM count(*) FROM public.sniper_live_entry_candidates_mux_v2();
END;
$smoke$;
NOTIFY pgrst,'reload schema';
COMMIT;
