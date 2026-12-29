-- All order retries are bounded, strictly pre-broadcast and ledger-preserving.
CREATE OR REPLACE FUNCTION sniper.buy_failure_retryable_before_broadcast(o sniper.live_orders)
RETURNS boolean LANGUAGE sql STABLE SET search_path TO '' AS $function$
 SELECT coalesce(o.side='buy' AND o.status='failed'
    AND o.signature IS NULL AND o.broadcast_started_at IS NULL
    AND o.submitted_at IS NULL AND o.confirmed_at IS NULL
    AND o.unknown_reconciled_at IS NULL AND o.fill_reconciled_at IS NULL
    AND o.error_code IN ('live_profitability_lane_capacity','buy_prebroadcast_build_failed')
    AND NOT EXISTS (SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id),false);
$function$;

-- Advisory only: final admission still acquires the existing account/lane lock.
CREATE OR REPLACE FUNCTION public.sniper_live_profitability_lane_available(p_telegram_id bigint,p_lane text)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $function$
 WITH lane AS (SELECT CASE p_lane WHEN 'prelaunch' THEN 'pre_launch_entry'
          WHEN 'jupiter' THEN 'dex' ELSE p_lane END AS strategy)
 SELECT CASE WHEN p_lane NOT IN ('prelaunch','first_launch','jupiter','boost_listing','pump') OR p_lane IS NULL
 THEN false ELSE (
   SELECT count(*) FROM (
     SELECT p.mint FROM sniper.positions p CROSS JOIN lane l
     WHERE p.telegram_id=p_telegram_id AND p.status IN ('buy_pending','open','sell_pending')
       AND coalesce(p.source_attribution->>'strategy',p.history_entry_strategy)=l.strategy
     UNION
     SELECT o.mint FROM sniper.live_orders o CROSS JOIN lane l
     WHERE o.telegram_id=p_telegram_id AND o.side='buy' AND o.source_attribution->>'strategy'=l.strategy
       AND (o.status IN ('prepared','broadcasting','submitted','unknown')
          OR (o.status='confirmed' AND NOT EXISTS (SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id)))
   ) exposed
 ) < 2 END;
$function$;
REVOKE ALL ON FUNCTION public.sniper_live_profitability_lane_available(bigint,text) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_profitability_lane_available(bigint,text) TO service_role;

CREATE OR REPLACE FUNCTION public.sniper_pre_launch_retry_release(p_create_id bigint,p_telegram_id bigint,p_order_id uuid)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $function$
BEGIN
  -- Only the first attempt, inside the existing 30-second CREATE window.
  IF NOT EXISTS (
    SELECT 1 FROM sniper.pre_launch_create_claims c
    JOIN sniper.pre_launch_create_events e ON e.id=c.create_id
    JOIN sniper.live_orders o ON o.id=p_order_id AND o.telegram_id=c.telegram_id AND o.mint=e.mint
    WHERE c.create_id=p_create_id AND c.telegram_id=p_telegram_id AND c.completed_at IS NULL
      AND e.received_at>=clock_timestamp()-interval '30 seconds'
      AND sniper.buy_failure_retryable_before_broadcast(o)
      AND (SELECT count(*) FROM sniper.live_orders x
           WHERE x.telegram_id=o.telegram_id AND x.mint=o.mint AND x.side='buy')=1
  ) THEN RETURN false; END IF;
  RETURN public.sniper_pre_launch_claim_release_diagnostic(
    p_create_id,p_telegram_id,'deferred','proven_prebroadcast_retry',
    jsonb_build_object('prior_order_id',p_order_id));
END;
$function$;
REVOKE ALL ON FUNCTION public.sniper_pre_launch_retry_release(bigint,bigint,uuid) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_pre_launch_retry_release(bigint,bigint,uuid) TO service_role;

CREATE OR REPLACE FUNCTION public.sniper_pre_launch_entry_price_gate(p_mint text, p_created_at timestamp with time zone)
 RETURNS TABLE(action text, reason text, low_price_sol numeric, last_price_sol numeric, premium_pct numeric, last_side text, last_event_at timestamp with time zone)
 LANGUAGE sql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
  WITH params AS (
    SELECT p_mint AS mint, p_created_at AS created_at, clock_timestamp() AS checked_at
  ),
  tape AS MATERIALIZED (
    SELECT t.id, t.price_sol, lower(t.side) AS side, t.event_at, t.received_at
    FROM sniper.token_trades t CROSS JOIN params p
    WHERE t.mint = p.mint AND t.price_sol > 0
      AND lower(t.side) IN ('buy', 'sell')
      AND t.event_at >= p.created_at - interval '1 second'
      AND t.event_at <= least(p.checked_at, p.created_at + interval '30 seconds')
      AND t.received_at >= p.created_at - interval '1 second'
      AND t.received_at <= p.checked_at
  ),
  stats AS (
    SELECT min(t.price_sol) FILTER (WHERE t.event_at <= p.created_at + interval '10 seconds') AS low_price,
      (array_agg(price_sol ORDER BY event_at DESC, id DESC))[1] AS last_price,
      (array_agg(side ORDER BY event_at DESC, id DESC))[1] AS last_side,
      (array_agg(event_at ORDER BY event_at DESC, id DESC))[1] AS last_event_at
    FROM tape t CROSS JOIN params p
  ),
  decision AS (
    SELECT s.*,
      CASE
        WHEN p.mint IS NULL OR p.mint !~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$' OR p.created_at IS NULL THEN 'invalid_request'
        WHEN p.created_at < p.checked_at - interval '30 seconds' OR p.created_at > p.checked_at + interval '2 seconds' THEN 'create_event_expired'
        WHEN s.low_price IS NULL OR s.last_price IS NULL THEN 'waiting_for_trade_tape'
        WHEN s.last_event_at < p.checked_at - interval '3 seconds' THEN 'trade_tape_stale'
        WHEN s.last_side <> 'buy' THEN 'waiting_for_buy_reclaim'
        WHEN s.last_price > s.low_price * 1.04 THEN 'price_chasing_rejected'
        ELSE 'curve_low_entry_ready'
      END AS reason
    FROM stats s CROSS JOIN params p
  )
  SELECT CASE WHEN d.reason = 'curve_low_entry_ready' THEN 'allow' ELSE 'defer' END,
    d.reason, d.low_price, d.last_price,
    CASE WHEN d.low_price > 0 AND d.last_price IS NOT NULL THEN ((d.last_price / d.low_price) - 1) * 100 ELSE NULL END,
    d.last_side, d.last_event_at
  FROM decision d;
$function$
;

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
    -- A DEX source tag is not DEX admission; the MUX excludes actually eligible DEX rows.

    AND EXISTS (
      SELECT 1
      FROM pg_catalog.unnest(c.source_keys) AS sk(source_key)
      JOIN public.sniper_smart_money_source_settings cfg ON cfg.singleton IS TRUE
      WHERE (
        (sk.source_key = ANY (ARRAY['dex_latest_boost','dex_top_boost','dex_latest_ads']::text[])
          AND coalesce(cfg.discovery_sources #>> '{boost_listing,enabled}','true')='true'
          AND coalesce(cfg.discovery_sources #>> ARRAY['boost_listing','sources',sk.source_key],'true')='true')
        OR (sk.source_key LIKE 'telegram:%'
          AND coalesce(cfg.discovery_sources #>> '{telegram_social,enabled}','true')='true'
          AND CASE WHEN sk.source_key='telegram:gmgn' THEN
              coalesce(cfg.discovery_sources #>> '{telegram_social,sources,gmgn_telegram}','true')='true'
            ELSE coalesce(cfg.discovery_sources #>> '{telegram_social,sources,telegram_public}','true')='true'
              AND coalesce(cfg.discovery_sources #>> ARRAY['telegram_social','sources','telegram_channels',split_part(sk.source_key,':',2)],'true')='true' END)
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
$function$
;

CREATE OR REPLACE FUNCTION sniper.first_launch_buy_candidates()
 RETURNS TABLE(telegram_id bigint, mint text, launch_at timestamp with time zone, entry_at timestamp with time zone, entry_price_sol numeric, entry_trader text, max_trade_sol numeric, max_slippage_bps integer)
 LANGUAGE sql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
  SELECT
    s.telegram_id,
    f.mint,
    f.launch_at,
    f.event_at,
    f.price_sol,
    f.trader,
    s.max_trade_sol,
    s.max_slippage_bps
  FROM sniper.first_launch_buys f
  JOIN sniper.launches l
    ON l.mint=f.mint
   AND l.creator=f.creator
  JOIN sniper.user_settings s
    ON s.enabled IS TRUE
   AND s.mode='live'
   AND s.live_armed IS TRUE
   AND s.live_confirmed_at IS NOT NULL
  CROSS JOIN LATERAL (
    SELECT min(t.event_at) AS first_buy_at
    FROM sniper.token_trades t
    WHERE t.mint=f.mint
      AND t.side='buy'
      AND t.signature IS NOT NULL
  ) first_trade
  CROSS JOIN LATERAL (
    SELECT count(DISTINCT t.signature)::integer AS buy_count
    FROM sniper.token_trades t
    WHERE t.mint=f.mint
      AND t.side='buy'
      AND t.signature IS NOT NULL
      AND t.event_at >= first_trade.first_buy_at
      AND t.event_at <= first_trade.first_buy_at + interval '4 seconds'
      AND t.event_at <= pg_catalog.clock_timestamp()
  ) trade_window
  CROSS JOIN LATERAL (
    SELECT
      count(*) FILTER (WHERE signature_sol > 0)::integer AS priced_buy_count,
      CASE
        WHEN coalesce(sum(signature_sol),0) > 0
          THEN max(signature_sol) / sum(signature_sol)
        ELSE 1::numeric
      END AS max_buy_share
    FROM (
      SELECT t.signature, max(t.sol_amount)::numeric AS signature_sol
      FROM sniper.token_trades t
      WHERE t.mint=f.mint
        AND t.side='buy'
        AND t.signature IS NOT NULL
        AND t.event_at >= first_trade.first_buy_at
        AND t.event_at <= first_trade.first_buy_at + interval '4 seconds'
        AND t.event_at <= pg_catalog.clock_timestamp()
      GROUP BY t.signature
    ) signature_buys
  ) concentration
  CROSS JOIN LATERAL sniper.live_entry_flow_quality_v2(f.mint,l.creator,pg_catalog.clock_timestamp()) quality
  WHERE sniper.first_buy_only_active()
    AND coalesce((
      SELECT discovery_sources #>> '{new_launches,enabled}'
      FROM public.sniper_smart_money_source_settings
      WHERE singleton
    ), 'true')='true'
    AND l.is_mayhem IS NOT TRUE
    AND first_trade.first_buy_at IS NOT NULL
    AND pg_catalog.clock_timestamp() >= first_trade.first_buy_at
    AND pg_catalog.clock_timestamp() >= first_trade.first_buy_at + interval '4 seconds'
    AND concentration.priced_buy_count = trade_window.buy_count
    AND concentration.max_buy_share <= 0.40
    AND quality.independent_buyers_5s >= 2
    AND quality.independent_buy_sol_5s > quality.sell_sol_5s
    AND quality.top_wallet_share <= 0.40
    AND quality.latest_trade_at >= pg_catalog.clock_timestamp()-interval '4 seconds'
    AND quality.latest_trade_side='buy'
    AND quality.latest_trade_trader IS NOT NULL AND quality.latest_trade_trader<>''
    AND quality.latest_trade_trader IS DISTINCT FROM l.creator
    AND (
      (l.creator_buy_sol > 0 AND l.creator_buy_sol < 15.0)
      OR (
        l.creator_buy_sol IS NULL
        AND coalesce((
          SELECT sum(dev_signature_buys.signature_sol)
          FROM (
            SELECT t.signature, max(t.sol_amount)::numeric AS signature_sol
            FROM sniper.token_trades t
            WHERE t.mint=f.mint
              AND t.trader=l.creator
              AND t.side='buy'
              AND t.signature IS NOT NULL
              AND t.event_at >= first_trade.first_buy_at
              AND t.event_at <= first_trade.first_buy_at + interval '4 seconds'
              AND t.event_at <= pg_catalog.clock_timestamp()
            GROUP BY t.signature
          ) dev_signature_buys
        ), 0) < 15.0
      )
    )
    AND f.price_sol > 0
    AND f.event_at BETWEEN pg_catalog.clock_timestamp()-interval '10 seconds'
                       AND pg_catalog.clock_timestamp()+interval '5 seconds'
    AND f.received_at BETWEEN pg_catalog.clock_timestamp()-interval '20 seconds'
                          AND pg_catalog.clock_timestamp()+interval '5 seconds'
    AND EXISTS (
      SELECT 1
      FROM sniper.wallets w
      WHERE w.telegram_id=s.telegram_id
        AND w.status='active'
        AND w.custody_mode='managed'
        AND w.vault_secret_id IS NOT NULL
    )
    AND NOT EXISTS (
      SELECT 1
      FROM sniper.positions p
      WHERE p.telegram_id=s.telegram_id
        AND p.mint=f.mint
    )
    AND NOT EXISTS (
      SELECT 1
      FROM sniper.live_orders o
      WHERE o.telegram_id=s.telegram_id
        AND o.mint=f.mint
        AND o.side='buy'
        AND NOT sniper.buy_failure_retryable_before_broadcast(o)
    )
    AND (SELECT count(*) FROM sniper.live_orders o
         WHERE o.telegram_id=s.telegram_id AND o.mint=f.mint AND o.side='buy') <= 1
    AND (
      SELECT count(*)
      FROM sniper.positions p
      WHERE p.telegram_id=s.telegram_id
        AND p.status IN ('buy_pending','open','sell_pending')
    ) + (
      SELECT count(*)
      FROM sniper.live_orders o
      WHERE o.telegram_id=s.telegram_id
        AND o.side='buy'
        AND (
          o.status IN ('prepared','broadcasting','submitted','unknown')
          OR (
            o.status='confirmed'
            AND NOT EXISTS (
              SELECT 1 FROM sniper.live_order_fills ff WHERE ff.order_id=o.id
            )
          )
        )
    ) < sniper.live_effective_open_limit(s.telegram_id,s.max_open_positions)
  ORDER BY f.event_at ASC, f.received_at ASC, f.mint ASC
  LIMIT 100;
$function$
;

CREATE OR REPLACE FUNCTION public.sniper_live_order_prepare(p_telegram_id bigint, p_client_order_id uuid, p_mint text, p_side text, p_amount numeric, p_amount_unit text)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE
  v_settings sniper.user_settings%rowtype;
  v_order sniper.live_orders%rowtype;
  v_wallet_id uuid;
  v_open_count integer;
  v_pending_buys integer;
  v_daily_loss numeric;
  v_available_tokens numeric;
  v_market_now timestamptz;
  v_latest_side text;
  v_latest_trader text;
  v_creator text;
  v_buy_sol numeric;
  v_sell_sol numeric;
BEGIN
  IF p_telegram_id IS NULL OR p_client_order_id IS NULL
     OR p_mint IS NULL OR pg_catalog.length(p_mint) NOT BETWEEN 32 AND 44
     OR p_mint !~ '^[1-9A-HJ-NP-Za-km-z]+$'
     OR p_side IS NULL OR p_side NOT IN ('buy','sell')
     OR p_amount IS NULL OR p_amount <= 0 OR p_amount >= 1000000000
     OR p_amount_unit IS NULL
     OR (p_side='buy' AND p_amount_unit<>'sol')
     OR (p_side='sell' AND p_amount_unit<>'token') THEN
    RAISE EXCEPTION 'invalid_live_order_request';
  END IF;
  SELECT * INTO v_settings FROM sniper.user_settings WHERE telegram_id=p_telegram_id FOR UPDATE;
  IF NOT FOUND OR NOT v_settings.enabled OR v_settings.mode<>'live'
     OR (p_side='buy' AND (NOT v_settings.live_armed OR v_settings.live_confirmed_at IS NULL)) THEN
    RAISE EXCEPTION 'live_trading_not_armed';
  END IF;
  SELECT id INTO v_wallet_id FROM sniper.wallets
   WHERE telegram_id=p_telegram_id AND status='active'
     AND custody_mode='managed' AND vault_secret_id IS NOT NULL
   ORDER BY created_at DESC LIMIT 1 FOR UPDATE;
  IF v_wallet_id IS NULL THEN RAISE EXCEPTION 'active_managed_wallet_required'; END IF;
  SELECT * INTO v_order FROM sniper.live_orders WHERE client_order_id=p_client_order_id;
  IF FOUND THEN
    IF v_order.telegram_id<>p_telegram_id OR v_order.mint<>p_mint
       OR v_order.side<>p_side OR v_order.amount<>p_amount OR v_order.amount_unit<>p_amount_unit THEN
      RAISE EXCEPTION 'live_order_idempotency_conflict';
    END IF;
    IF p_side='buy' AND sniper.buy_failure_retryable_before_broadcast(v_order)
       AND pg_catalog.current_setting('app.sniper_first_buy_dex_route',true) IS DISTINCT FROM 'on'
       AND pg_catalog.current_setting('app.sniper_boost_listing_authorized',true) IS DISTINCT FROM 'on'
       AND pg_catalog.current_setting('app.sniper_zombcash_direct_authorized',true) IS DISTINCT FROM 'on'
       AND (SELECT count(*) FROM sniper.live_orders x WHERE x.telegram_id=p_telegram_id
            AND x.mint=p_mint AND x.side='buy')=1 THEN
      -- One new deterministic identity; retain failed order unchanged. Continue
      -- through all normal capacity, position, price and safety checks.
      p_client_order_id := pg_catalog.md5('sniper-live-safe-retry:'||v_order.client_order_id::text)::uuid;
      IF EXISTS (SELECT 1 FROM sniper.live_orders x WHERE x.client_order_id=p_client_order_id) THEN
        RAISE EXCEPTION 'live_order_idempotency_conflict';
      END IF;
    ELSE
    RETURN pg_catalog.jsonb_build_object(
      'orderId',v_order.id,'clientOrderId',v_order.client_order_id,'mint',v_order.mint,
      'side',v_order.side,'amount',v_order.amount,'amountUnit',v_order.amount_unit,
      'status',v_order.status,'signature',v_order.signature,'createdAt',v_order.created_at
    );
    END IF;
  END IF;
  IF p_side='buy' THEN
    IF p_amount > v_settings.max_trade_sol THEN
    IF p_amount > v_settings.max_trade_sol * 2
       OR (pg_catalog.current_setting('app.sniper_gecko_gmgn_cto_double_lot_authorized', true) IS DISTINCT FROM 'on'
           AND NOT public.sniper_live_exact_gecko_gmgn_cto_double_lot_allowed(p_telegram_id,p_mint,p_amount)) THEN
      RAISE EXCEPTION 'live_order_exceeds_max_trade';
    END IF;
  END IF;
    SELECT count(*)::integer INTO v_open_count FROM sniper.positions p
     WHERE p.telegram_id=p_telegram_id AND p.wallet_id=v_wallet_id
       AND p.status IN ('buy_pending','open','sell_pending');
    SELECT count(*)::integer INTO v_pending_buys FROM sniper.live_orders o
     WHERE o.telegram_id=p_telegram_id AND o.side='buy'
       AND (o.status IN ('prepared','broadcasting','submitted','unknown')
         OR (o.status='confirmed' AND NOT EXISTS (
           SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id
         )));
    IF coalesce(v_open_count,0)+coalesce(v_pending_buys,0)>=sniper.live_effective_open_limit(p_telegram_id,v_settings.max_open_positions) THEN
      RAISE EXCEPTION 'live_max_open_positions_reached';
    END IF;
    IF EXISTS(SELECT 1 FROM sniper.positions p WHERE p.telegram_id=p_telegram_id
      AND p.wallet_id=v_wallet_id AND p.mint=p_mint
      AND p.status IN ('buy_pending','open','sell_pending','parked')) THEN
      RAISE EXCEPTION 'live_position_already_open';
    END IF;
    IF EXISTS(
      SELECT 1 FROM sniper.live_orders o
      WHERE o.telegram_id=p_telegram_id AND o.mint=p_mint AND o.side='buy'
        AND (
          o.status IN ('prepared','broadcasting','submitted','unknown')
          OR (o.status='confirmed' AND NOT EXISTS (
            SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id
          ))
        )
    ) THEN
      RAISE EXCEPTION 'live_buy_already_pending_or_unreconciled';
    END IF;
    -- The direct-ZOMBCASH checkbox explicitly requests a continuous cycle.
    -- Bypass only the generic "do not re-enter after a loss" gate for this
    -- narrowly authorized transaction; retain the daily loss limit below.
    IF pg_catalog.current_setting('app.sniper_zombcash_direct_authorized', true) IS DISTINCT FROM 'on'
       AND NOT public.sniper_repeat_buy_allowed(p_telegram_id,p_mint) THEN
      RAISE EXCEPTION 'repeat_buy_not_allowed_after_loss_or_unknown';
    END IF;
    SELECT coalesce(sum(p.net_pnl_sol) FILTER(WHERE p.net_pnl_sol<0),0) INTO v_daily_loss
      FROM sniper.positions p WHERE p.telegram_id=p_telegram_id AND p.status='closed'
       AND p.closed_at>=pg_catalog.date_trunc('day',pg_catalog.now());
    IF v_settings.max_daily_loss_sol>0 AND abs(least(0,coalesce(v_daily_loss,0)))>=v_settings.max_daily_loss_sol THEN
      RAISE EXCEPTION 'live_daily_loss_limit_reached';
    END IF;

    IF pg_catalog.current_setting('app.sniper_boost_listing_authorized', true) IS DISTINCT FROM 'on'
       AND pg_catalog.current_setting('app.sniper_zombcash_direct_authorized', true) IS DISTINCT FROM 'on'
       AND pg_catalog.current_setting('app.sniper_pre_launch_authorized', true) IS DISTINCT FROM 'on' THEN
      IF sniper.first_buy_only_active()
         AND pg_catalog.current_setting('app.sniper_first_buy_dex_route',true) IS DISTINCT FROM 'on'
         AND EXISTS (
           SELECT 1 FROM sniper.first_launch_buy_candidates() c
           WHERE c.telegram_id=p_telegram_id AND c.mint=p_mint AND c.max_trade_sol=p_amount
         ) THEN
        NULL;
      ELSE
        v_market_now := pg_catalog.clock_timestamp();
        SELECT l.creator INTO v_creator FROM sniper.launches l WHERE l.mint=p_mint;
        IF NOT FOUND THEN RAISE EXCEPTION 'live_entry_signal_stale_or_reversed'; END IF;
        SELECT
          (array_agg(t.side ORDER BY t.event_at DESC,t.id DESC)
            FILTER (WHERE t.side='buy' AND (v_creator IS NULL OR t.trader IS DISTINCT FROM v_creator)))[1],
          (array_agg(t.trader ORDER BY t.event_at DESC,t.id DESC)
            FILTER (WHERE t.side='buy' AND (v_creator IS NULL OR t.trader IS DISTINCT FROM v_creator)))[1],
          coalesce(sum(t.sol_amount) FILTER (WHERE t.side='buy' AND (v_creator IS NULL OR t.trader IS DISTINCT FROM v_creator)),0),
          coalesce(sum(t.sol_amount) FILTER (WHERE t.side='sell'),0)
        INTO v_latest_side,v_latest_trader,v_buy_sol,v_sell_sol
        FROM sniper.token_trades t
        WHERE t.mint=p_mint
          AND t.event_at BETWEEN v_market_now-interval '5 seconds' AND v_market_now
          AND t.received_at BETWEEN v_market_now-interval '5 seconds' AND v_market_now+interval '5 seconds'
          AND t.price_sol>0 AND t.sol_amount>0 AND t.token_amount>0;
        IF v_latest_side IS DISTINCT FROM 'buy' OR v_latest_trader IS NULL
           OR (v_creator IS NOT NULL AND v_latest_trader=v_creator) THEN
          RAISE EXCEPTION 'live_entry_signal_stale_or_reversed';
        END IF;
        IF v_sell_sol>=0.20 AND v_sell_sol>=1.5*greatest(v_buy_sol,0.001) THEN
          RAISE EXCEPTION 'live_entry_sell_pressure';
        END IF;
      END IF;
    END IF;
  ELSE
    PERFORM 1 FROM sniper.positions p WHERE p.telegram_id=p_telegram_id
      AND p.wallet_id=v_wallet_id AND p.mint=p_mint AND p.status IN ('open','parked') FOR UPDATE;
    SELECT coalesce(sum(p.quantity),0) INTO v_available_tokens FROM sniper.positions p
     WHERE p.telegram_id=p_telegram_id AND p.wallet_id=v_wallet_id
       AND p.mint=p_mint AND p.status IN ('open','parked');
    IF coalesce(v_available_tokens,0)<=0 THEN RAISE EXCEPTION 'live_position_not_open'; END IF;
    IF p_amount>v_available_tokens THEN RAISE EXCEPTION 'live_sell_exceeds_available_quantity'; END IF;
    IF EXISTS(SELECT 1 FROM sniper.live_orders o WHERE o.telegram_id=p_telegram_id
      AND o.wallet_id=v_wallet_id AND o.mint=p_mint AND o.side='sell'
      AND o.status IN ('prepared','broadcasting','submitted','unknown'))
      OR EXISTS(SELECT 1 FROM sniper.live_orders o
      WHERE o.telegram_id=p_telegram_id AND o.wallet_id=v_wallet_id
      AND o.mint=p_mint AND o.side='sell' AND o.status='confirmed'
      AND NOT EXISTS(SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id)) THEN
      RAISE EXCEPTION 'live_sell_already_pending';
    END IF;
  END IF;
  INSERT INTO sniper.live_orders(telegram_id,client_order_id,mint,side,amount,amount_unit,wallet_id)
  VALUES(p_telegram_id,p_client_order_id,p_mint,p_side,p_amount,p_amount_unit,v_wallet_id)
  RETURNING * INTO v_order;
  RETURN pg_catalog.jsonb_build_object(
    'orderId',v_order.id,'clientOrderId',v_order.client_order_id,'mint',v_order.mint,
    'side',v_order.side,'amount',v_order.amount,'amountUnit',v_order.amount_unit,
    'status',v_order.status,'signature',v_order.signature,'createdAt',v_order.created_at
  );
END;
$function$
;

CREATE OR REPLACE FUNCTION sniper.buy_failure_proven_not_sent(o sniper.live_orders)
 RETURNS boolean
 LANGUAGE sql
 STABLE
 SET search_path TO ''
AS $function$
  SELECT sniper.buy_failure_retryable_before_broadcast(o) OR coalesce(o.side='buy' AND o.status='failed'
    AND o.signature IS NULL AND o.submitted_at IS NULL AND o.confirmed_at IS NULL
    AND o.unknown_reconciled_at IS NULL AND o.fill_reconciled_at IS NULL
    AND o.error_code IN ('jupiter_buy_reference_price_rejected',
                         'jupiter_dex_round_trip_too_expensive',
                         'buy_prebroadcast_build_failed')
    AND NOT EXISTS (SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id),false);
$function$
;

CREATE OR REPLACE FUNCTION public.sniper_live_pre_launch_order_prepare(p_telegram_id bigint, p_client_order_id uuid, p_mint text, p_amount numeric)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE
  v_enabled boolean;
  v_create sniper.pre_launch_create_events%rowtype;
  v_order jsonb;
  v_independent_buyers integer;
  v_independent_buy_sol numeric;
  v_top_wallet_share numeric;
  v_buy_sol_5s numeric;
  v_sell_sol_5s numeric;
  v_check_at timestamptz;
BEGIN
  IF p_telegram_id IS NULL OR p_client_order_id IS NULL
     OR p_mint IS NULL OR p_mint !~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'
     OR p_amount IS NULL OR p_amount <= 0 OR p_amount >= 1000000000 THEN
    RAISE EXCEPTION 'invalid_pre_launch_order_request';
  END IF;

  SELECT coalesce(
    (s.discovery_sources #>> '{pre_launch_entry,enabled}') = 'true',
    false
  ) INTO v_enabled
  FROM public.sniper_smart_money_source_settings s
  WHERE s.singleton = true
  FOR SHARE;
  IF NOT coalesce(v_enabled,false) THEN
    RAISE EXCEPTION 'pre_launch_entry_disabled';
  END IF;

  SELECT * INTO v_create
  FROM sniper.pre_launch_create_events e
  WHERE e.mint = p_mint
    AND e.status IN ('curve_ready','queued')
    AND e.received_at >= clock_timestamp() - interval '30 seconds'
  ORDER BY e.received_at DESC, e.id DESC
  LIMIT 1
  FOR UPDATE;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'pre_launch_create_not_curve_ready';
  END IF;

  -- Recheck the same tape quality as candidate discovery before preparing a BUY.
  v_check_at := clock_timestamp();
  SELECT q.independent_buyers_5s,q.independent_buy_sol_3s,q.top_wallet_share,q.independent_buy_sol_5s,q.sell_sol_5s
    INTO v_independent_buyers,v_independent_buy_sol,v_top_wallet_share,v_buy_sol_5s,v_sell_sol_5s
  FROM sniper.live_entry_flow_quality(p_mint,v_create.creator,v_check_at) q;
  IF coalesce(v_independent_buyers,0)<2 THEN
    RAISE EXCEPTION 'pre_launch_insufficient_independent_buyers:%,required:2,window_seconds:5',
      coalesce(v_independent_buyers,0);
  END IF;
  IF coalesce(v_independent_buy_sol,0)<0.1 THEN
    RAISE EXCEPTION 'pre_launch_insufficient_buy_volume_3s:%,required:0.1_SOL,window_seconds:3',
      coalesce(v_independent_buy_sol,0);
  END IF;
  IF coalesce(v_buy_sol_5s,0)<0.5 THEN
    RAISE EXCEPTION 'pre_launch_insufficient_buy_volume_5s';
  END IF;
  IF coalesce(v_buy_sol_5s,0)<=coalesce(v_sell_sol_5s,0) THEN
    RAISE EXCEPTION 'pre_launch_net_sell_pressure';
  END IF;
  IF coalesce(v_top_wallet_share,1)>0.55 THEN
    RAISE EXCEPTION 'pre_launch_concentrated_buy_volume';
  END IF;

  IF NOT EXISTS (
    SELECT 1 FROM public.sniper_pre_launch_entry_price_gate(p_mint,v_create.received_at)
    WHERE action='allow'
  ) THEN
    RAISE EXCEPTION 'pre_launch_curve_low_entry_not_ready';
  END IF;
  PERFORM pg_catalog.set_config('app.sniper_pre_launch_authorized', 'on', true);
  v_order := public.sniper_live_order_prepare(
    p_telegram_id, p_client_order_id, p_mint, 'buy', p_amount, 'sol'
  );
  PERFORM pg_catalog.set_config('app.sniper_pre_launch_authorized', 'off', true);

  UPDATE sniper.pre_launch_create_events
  SET status = 'queued', updated_at = clock_timestamp()
  WHERE id = v_create.id
    AND status IN ('curve_ready','queued');

  RETURN v_order || jsonb_build_object(
    'preLaunchCreateId', v_create.id,
    'creationSignature', v_create.creation_signature,
    'creationSlot', v_create.creation_slot,
    'bondingCurve', v_create.bonding_curve,
    'eventAttribution', v_create.attribution,
    'independentBuyers5s', v_independent_buyers,
    'requiredIndependentBuyers5s', 2,
    'independentBuyVolume3sSol', v_independent_buy_sol,
    'topIndependentWalletShare5s', v_top_wallet_share,
    'independentBuyVolume5sSol', v_buy_sol_5s,
    'sellVolume5sSol', v_sell_sol_5s,
    'requiredIndependentBuyVolume3sSol', 0.1
  );
END;
$function$
;
