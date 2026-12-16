-- Expose only this account's parked Live positions to the trusted API worker.
CREATE OR REPLACE FUNCTION public.sniper_live_parked_positions(p_telegram_id bigint)
RETURNS jsonb
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path TO ''
AS $function$
  SELECT coalesce(
    pg_catalog.jsonb_agg(
      pg_catalog.jsonb_build_object(
        'position_id',p.id,
        'telegram_id',p.telegram_id,
        'wallet_id',p.wallet_id,
        'mint',p.mint,
        'token_symbol',p.token_symbol,
        'quantity',p.quantity,
        'invested_sol',p.invested_sol,
        'realized_proceeds_sol',p.realized_proceeds_sol,
        'total_fees_sol',p.total_fees_sol,
        'net_pnl_sol',p.net_pnl_sol,
        'parked_at',p.parked_at,
        'parked_reason',p.parked_reason,
        'last_exit_order_id',p.last_exit_order_id,
        'latest_sell_status',o.status,
        'latest_sell_error_code',o.error_code,
        'latest_sell_signature',o.signature,
        'latest_sell_created_at',o.created_at,
        'latest_sell_fill_exists',coalesce(o.fill_exists,false)
      ) ORDER BY p.parked_at DESC NULLS LAST
    ),
    '[]'::jsonb
  )
  FROM sniper.positions p
  LEFT JOIN LATERAL (
    SELECT lo.status,lo.error_code,lo.signature,lo.created_at,
           EXISTS(SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=lo.id) AS fill_exists
      FROM sniper.live_orders lo
     WHERE lo.telegram_id=p.telegram_id
       AND lo.wallet_id=p.wallet_id
       AND lo.mint=p.mint
       AND lo.side='sell'
     ORDER BY lo.created_at DESC,lo.id DESC
     LIMIT 1
  ) o ON true
  WHERE p.telegram_id=p_telegram_id
    AND p.status='parked'
    AND p.quantity > 0;
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_parked_positions(bigint) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_parked_positions(bigint) TO service_role;

-- Permit a SELL against a parked ledger row only; keep all existing BUY and
-- account-level live-armed safeguards. Parked rows are not reopened by this.
CREATE OR REPLACE FUNCTION public.sniper_live_order_prepare(
  p_telegram_id bigint,
  p_client_order_id uuid,
  p_mint text,
  p_side text,
  p_amount numeric,
  p_amount_unit text
)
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

  SELECT * INTO v_settings FROM sniper.user_settings
   WHERE telegram_id=p_telegram_id FOR UPDATE;
  IF NOT FOUND OR NOT v_settings.enabled OR v_settings.mode<>'live'
     OR NOT v_settings.live_armed OR v_settings.live_confirmed_at IS NULL THEN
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
       OR v_order.side<>p_side OR v_order.amount<>p_amount
       OR v_order.amount_unit<>p_amount_unit THEN
      RAISE EXCEPTION 'live_order_idempotency_conflict';
    END IF;
    RETURN pg_catalog.jsonb_build_object(
      'orderId',v_order.id,'clientOrderId',v_order.client_order_id,
      'mint',v_order.mint,'side',v_order.side,'amount',v_order.amount,
      'amountUnit',v_order.amount_unit,'status',v_order.status,
      'signature',v_order.signature,'createdAt',v_order.created_at
    );
  END IF;

  IF p_side='buy' THEN
    IF p_amount>v_settings.max_trade_sol THEN RAISE EXCEPTION 'live_order_exceeds_max_trade'; END IF;
    SELECT count(*)::integer INTO v_open_count FROM sniper.positions p
     WHERE p.telegram_id=p_telegram_id AND p.wallet_id=v_wallet_id
       AND p.status IN ('buy_pending','open','sell_pending');
    SELECT count(*)::integer INTO v_pending_buys FROM sniper.live_orders o
     WHERE o.telegram_id=p_telegram_id AND o.side='buy'
       AND o.status IN ('prepared','broadcasting','submitted','unknown');
    IF coalesce(v_open_count,0)+coalesce(v_pending_buys,0)>=v_settings.max_open_positions THEN
      RAISE EXCEPTION 'live_max_open_positions_reached';
    END IF;
    IF EXISTS (SELECT 1 FROM sniper.positions p
      WHERE p.telegram_id=p_telegram_id AND p.wallet_id=v_wallet_id
        AND p.mint=p_mint AND p.status IN ('buy_pending','open','sell_pending')) THEN
      RAISE EXCEPTION 'live_position_already_open';
    END IF;
    SELECT coalesce(sum(p.net_pnl_sol) FILTER (WHERE p.net_pnl_sol<0),0)
      INTO v_daily_loss FROM sniper.positions p
     WHERE p.telegram_id=p_telegram_id AND p.status='closed'
       AND p.closed_at>=pg_catalog.date_trunc('day',pg_catalog.now());
    IF v_settings.max_daily_loss_sol>0
       AND abs(least(0,coalesce(v_daily_loss,0)))>=v_settings.max_daily_loss_sol THEN
      RAISE EXCEPTION 'live_daily_loss_limit_reached';
    END IF;
  ELSE
    PERFORM 1 FROM sniper.positions p
     WHERE p.telegram_id=p_telegram_id AND p.wallet_id=v_wallet_id
       AND p.mint=p_mint AND p.status IN ('open','parked')
     FOR UPDATE;
    SELECT coalesce(sum(p.quantity),0) INTO v_available_tokens
      FROM sniper.positions p
     WHERE p.telegram_id=p_telegram_id AND p.wallet_id=v_wallet_id
       AND p.mint=p_mint AND p.status IN ('open','parked');
    IF coalesce(v_available_tokens,0)<=0 THEN RAISE EXCEPTION 'live_position_not_open'; END IF;
    IF p_amount>v_available_tokens THEN RAISE EXCEPTION 'live_sell_exceeds_available_quantity'; END IF;
    IF EXISTS (
      SELECT 1 FROM sniper.live_orders o
       WHERE o.telegram_id=p_telegram_id AND o.wallet_id=v_wallet_id
         AND o.mint=p_mint AND o.side='sell'
         AND o.status IN ('prepared','broadcasting','submitted','unknown')
    ) OR EXISTS (
      SELECT 1 FROM sniper.live_orders o
      JOIN sniper.live_order_fills f ON f.order_id=o.id
       WHERE o.telegram_id=p_telegram_id AND o.wallet_id=v_wallet_id
         AND o.mint=p_mint AND o.side='sell'
         AND o.status='confirmed'
         AND o.created_at>=pg_catalog.now()-interval '10 minutes'
    ) THEN
      RAISE EXCEPTION 'live_sell_already_pending';
    END IF;
  END IF;

  INSERT INTO sniper.live_orders (
    telegram_id,client_order_id,mint,side,amount,amount_unit,wallet_id
  ) VALUES (
    p_telegram_id,p_client_order_id,p_mint,p_side,p_amount,p_amount_unit,v_wallet_id
  ) RETURNING * INTO v_order;

  RETURN pg_catalog.jsonb_build_object(
    'orderId',v_order.id,'clientOrderId',v_order.client_order_id,
    'mint',v_order.mint,'side',v_order.side,'amount',v_order.amount,
    'amountUnit',v_order.amount_unit,'status',v_order.status,
    'signature',v_order.signature,'createdAt',v_order.created_at
  );
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_order_prepare(bigint,uuid,text,text,numeric,text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_order_prepare(bigint,uuid,text,text,numeric,text) TO service_role;
