-- Atomic live BUY signal revalidation and bounded verified SELL recovery.
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '15s';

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
      AND p.status IN ('buy_pending','open','sell_pending')) THEN
      RAISE EXCEPTION 'live_position_already_open';
    END IF;
    SELECT coalesce(sum(p.net_pnl_sol) FILTER(WHERE p.net_pnl_sol<0),0) INTO v_daily_loss
      FROM sniper.positions p WHERE p.telegram_id=p_telegram_id AND p.status='closed'
       AND p.closed_at>=pg_catalog.date_trunc('day',pg_catalog.now());
    IF v_settings.max_daily_loss_sol>0 AND abs(least(0,coalesce(v_daily_loss,0)))>=v_settings.max_daily_loss_sol THEN
      RAISE EXCEPTION 'live_daily_loss_limit_reached';
    END IF;

    -- No extra RPC or intentional wait: check the same live market gate at
    -- order preparation, after locks and risk checks. Do not reuse a stale
    -- candidate if the last market event has changed to a SELL.
    v_market_now := pg_catalog.clock_timestamp();
    SELECT l.creator INTO v_creator FROM sniper.launches l WHERE l.mint=p_mint;
    IF NOT FOUND THEN RAISE EXCEPTION 'live_entry_signal_stale_or_reversed'; END IF;
    SELECT
      (array_agg(t.side ORDER BY t.event_at DESC,t.id DESC))[1],
      (array_agg(t.trader ORDER BY t.event_at DESC,t.id DESC))[1],
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side='buy'
        AND (v_creator IS NULL OR t.trader IS DISTINCT FROM v_creator)),0),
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

CREATE OR REPLACE FUNCTION public.sniper_live_exit_retry_allowed(p_order_id uuid, p_cooldown_seconds integer DEFAULT 30)
 RETURNS boolean
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE
  v_status text;
  v_side text;
  v_created_at timestamptz;
  v_error_code text;
  v_updated_at timestamptz;
  v_signature text;
  v_cooldown_seconds integer := greatest(1, least(coalesce(p_cooldown_seconds, 30), 900));
BEGIN
  IF p_order_id IS NULL THEN RETURN true; END IF;

  SELECT o.status, o.side, o.created_at, o.error_code, o.updated_at, o.signature
    INTO v_status, v_side, v_created_at, v_error_code, v_updated_at, v_signature
    FROM sniper.live_orders o
   WHERE o.id = p_order_id;

  IF NOT FOUND OR v_side <> 'sell' THEN RETURN false; END IF;

  IF v_status = 'confirmed' THEN
    RETURN EXISTS (
      SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id = p_order_id
    );
  END IF;

  -- The reconciler has already waited 180s and observed no signature or
  -- getTransaction result. Do not make this terminal SELL wait the remainder
  -- of a generic 300s rejection cooldown. Re-preflight and balance checks
  -- remain mandatory in the caller; all other failure paths retain cooldown.
  IF v_status = 'failed'
     AND v_error_code = 'signature_absent_after_blockhash_expiry'
     AND v_signature IS NOT NULL THEN
    RETURN v_created_at <= pg_catalog.now() - interval '180 seconds'
       AND v_updated_at <= pg_catalog.now() - interval '5 seconds';
  END IF;

  -- Only a signed SELL proven failed at confirmed/finalized commitment may
  -- recover early. Limit fast recovery to one per mint/wallet per rolling
  -- minute; repeated failures retain the existing generic cooldown.
  IF v_status = 'failed'
     AND v_error_code = 'confirmed_sell_chain_failure'
     AND v_signature IS NOT NULL
     AND v_updated_at <= pg_catalog.now() - interval '5 seconds'
     AND (SELECT count(*)
          FROM sniper.live_orders recent
          JOIN sniper.live_orders target ON target.id=p_order_id
          WHERE recent.telegram_id=target.telegram_id
            AND recent.wallet_id=target.wallet_id
            AND recent.mint=target.mint
            AND recent.side='sell'
            AND recent.status='failed'
            AND recent.error_code='confirmed_sell_chain_failure'
            AND recent.updated_at>=pg_catalog.now()-interval '60 seconds'
         ) <= 1 THEN
    RETURN true;
  END IF;

  IF v_status = 'failed'
     AND v_error_code = 'pump_program_overflow_6024_after_fresh_quote' THEN
    -- Automatic retries are allowed only after the caller's full cooldown;
    -- PR #176 adds fresh multi-pool simulation before any new broadcast.
    RETURN v_created_at <= pg_catalog.now()
      - pg_catalog.make_interval(secs => v_cooldown_seconds);
  END IF;

  IF v_status = 'failed' THEN
    RETURN v_created_at <= pg_catalog.now()
      - pg_catalog.make_interval(secs => v_cooldown_seconds);
  END IF;

  IF v_status = 'unknown'
     AND v_created_at < pg_catalog.now() - interval '180 seconds' THEN
    RETURN true;
  END IF;

  RETURN false;
END;
$function$;
