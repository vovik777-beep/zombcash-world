-- Pre-Launch skips only ordinary token strategy gates. Canonical Live
-- technical checks, repeat-buy policy and financial risk limits remain active.
BEGIN;
SET LOCAL lock_timeout='3s';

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
    RETURN pg_catalog.jsonb_build_object(
      'orderId',v_order.id,'clientOrderId',v_order.client_order_id,'mint',v_order.mint,
      'side',v_order.side,'amount',v_order.amount,'amountUnit',v_order.amount_unit,
      'status',v_order.status,'signature',v_order.signature,'createdAt',v_order.created_at
    );
  END IF;
  IF p_side='buy' THEN
    IF p_amount>v_settings.max_trade_sol THEN RAISE EXCEPTION 'live_order_exceeds_max_trade'; END IF;
    SELECT count(*)::integer INTO v_open_count FROM sniper.positions p
     WHERE p.telegram_id=p_telegram_id AND p.wallet_id=v_wallet_id
       AND p.status IN ('buy_pending','open','sell_pending');
    SELECT count(*)::integer INTO v_pending_buys FROM sniper.live_orders o
     WHERE o.telegram_id=p_telegram_id AND o.side='buy'
       AND (o.status IN ('prepared','broadcasting','submitted','unknown')
         OR (o.status='confirmed' AND NOT EXISTS (
           SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id
         )));
    IF coalesce(v_open_count,0)+coalesce(v_pending_buys,0)>=v_settings.max_open_positions THEN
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
$function$;


CREATE OR REPLACE FUNCTION public.sniper_live_pre_launch_order_prepare(
  p_telegram_id bigint,
  p_client_order_id uuid,
  p_mint text,
  p_amount numeric
) RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_enabled boolean;
  v_create sniper.pre_launch_create_events%rowtype;
  v_order jsonb;
BEGIN
  IF p_telegram_id IS NULL OR p_client_order_id IS NULL
     OR p_mint IS NULL OR p_mint !~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'
     OR p_amount IS NULL OR p_amount <= 0 OR p_amount >= 1000000000 THEN
    RAISE EXCEPTION 'invalid_pre_launch_order_request';
  END IF;

  -- Global operator toggle: missing, malformed or disabled always fails closed.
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

  -- Only a CREATE confirmed on-chain and with a verified live Pump curve can
  -- be consumed. Serialize competing workers on this exact CREATE identity.
  SELECT * INTO v_create
  FROM sniper.pre_launch_create_events e
  WHERE e.mint = p_mint
    AND e.status IN ('curve_ready','queued')
    AND e.received_at >= clock_timestamp() - interval '10 minutes'
  ORDER BY e.received_at DESC, e.id DESC
  LIMIT 1
  FOR UPDATE;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'pre_launch_create_not_curve_ready';
  END IF;

  -- Keep the canonical Live lifecycle's technical/risk invariants and its
  -- idempotent order row. No discovery, token-quality, LP, momentum or
  -- cross-strategy candidate filters are evaluated here.
  -- Transaction-local authorization is issued only after the global
  -- switch and confirmed CREATE/curve checks above. It skips only ordinary
  -- strategy signal/pressure filters in the canonical Live order function.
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
    'eventAttribution', v_create.attribution
  );
END;
$function$;

NOTIFY pgrst, 'reload schema';
COMMIT;
