-- Persist the reason for each SELL order and the final position close.
ALTER TABLE sniper.live_orders
  ADD COLUMN IF NOT EXISTS exit_reason text;

ALTER TABLE sniper.positions
  ADD COLUMN IF NOT EXISTS close_reason text;

CREATE OR REPLACE FUNCTION public.sniper_live_order_set_exit_reason(
  p_order_id uuid,
  p_exit_reason text
) RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_updated integer;
BEGIN
  IF p_order_id IS NULL OR p_exit_reason IS NULL OR p_exit_reason NOT IN (
    'stop',
    'take_profit',
    'profit_lock',
    'take_profit_stage_1',
    'take_profit_stage_2',
    'trailing_profit_exit',
    'flash_dump',
    'stagnant',
    'dex_stagnant',
    'expired_unknown_sell_recovery',
    'manual',
    'parked_recovery',
    'unspecified'
  ) THEN
    RETURN false;
  END IF;

  UPDATE sniper.live_orders
     SET exit_reason = p_exit_reason
   WHERE id = p_order_id
     AND side = 'sell'
     AND status = 'prepared'
     AND (exit_reason IS NULL OR exit_reason = p_exit_reason);

  GET DIAGNOSTICS v_updated = ROW_COUNT;
  RETURN v_updated = 1;
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_order_set_exit_reason(uuid,text) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.sniper_live_order_set_exit_reason(uuid,text) FROM anon;
REVOKE ALL ON FUNCTION public.sniper_live_order_set_exit_reason(uuid,text) FROM authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_order_set_exit_reason(uuid,text) TO service_role;

CREATE OR REPLACE FUNCTION public.sniper_live_position_apply_fill(
  p_order_id uuid,
  p_token_amount numeric,
  p_sol_amount numeric,
  p_fee_sol numeric DEFAULT 0,
  p_chain_slot bigint DEFAULT NULL::bigint,
  p_block_time timestamp with time zone DEFAULT NULL::timestamp with time zone
) RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_order sniper.live_orders%rowtype;
  v_position sniper.positions%rowtype;
  v_fill sniper.live_order_fills%rowtype;
  v_wallet_id uuid;
  v_position_id uuid;
  v_price numeric;
  v_remaining_quantity numeric;
  v_allocated_cost numeric;
  v_remaining_invested numeric;
  v_realized_proceeds numeric;
  v_initial_invested numeric;
  v_total_fees numeric;
  v_expected_exit numeric;
  v_gross_pnl numeric;
  v_net_pnl numeric;
  v_net_pct numeric;
  v_closed boolean;
  v_block_time timestamptz;
  v_result_status text;
BEGIN
  IF p_order_id IS NULL
     OR p_token_amount IS NULL OR p_token_amount <= 0
     OR p_sol_amount IS NULL OR p_sol_amount < 0
     OR p_fee_sol IS NULL OR p_fee_sol < 0 THEN
    RAISE EXCEPTION 'invalid_live_fill';
  END IF;

  SELECT * INTO v_order FROM sniper.live_orders WHERE id = p_order_id FOR UPDATE;
  IF NOT FOUND OR v_order.status <> 'confirmed' OR v_order.signature IS NULL THEN
    RAISE EXCEPTION 'live_order_not_confirmed';
  END IF;
  IF v_order.side = 'buy' AND p_sol_amount <= 0 THEN
    RAISE EXCEPTION 'invalid_live_buy_fill_amount';
  END IF;

  SELECT * INTO v_fill FROM sniper.live_order_fills WHERE order_id = p_order_id;
  IF FOUND THEN
    RETURN pg_catalog.jsonb_build_object(
      'duplicate',true,'orderId',v_fill.order_id,'positionId',v_fill.position_id,
      'side',v_fill.side,'tokenAmount',v_fill.token_amount,'solAmount',v_fill.sol_amount
    );
  END IF;

  v_wallet_id := v_order.wallet_id;
  IF v_wallet_id IS NULL THEN RAISE EXCEPTION 'live_order_wallet_missing'; END IF;
  IF v_order.side = 'sell' AND p_token_amount > v_order.amount THEN
    RAISE EXCEPTION 'live_fill_exceeds_order_amount';
  END IF;

  v_price := p_sol_amount / p_token_amount;
  v_block_time := coalesce(p_block_time,pg_catalog.now());

  IF v_order.side = 'buy' THEN
    IF EXISTS (
      SELECT 1 FROM sniper.positions p
       WHERE p.telegram_id = v_order.telegram_id AND p.wallet_id = v_wallet_id
         AND p.mint = v_order.mint
         AND p.status IN ('buy_pending','open','sell_pending','parked')
    ) THEN RAISE EXCEPTION 'live_position_already_open'; END IF;

    INSERT INTO sniper.positions (
      telegram_id,wallet_id,mint,status,entry_price,quantity,invested_sol,
      initial_invested_sol,realized_proceeds_sol,expected_exit_sol,
      gross_pnl_sol,total_fees_sol,net_pnl_sol,net_pnl_pct,
      opened_at,entry_order_id,last_mark_price,last_mark_at
    ) VALUES (
      v_order.telegram_id,v_wallet_id,v_order.mint,'open',v_price,p_token_amount,p_sol_amount,
      p_sol_amount,0,p_sol_amount,0,p_fee_sol,-p_fee_sol,(-p_fee_sol / p_sol_amount) * 100,
      v_block_time,p_order_id,v_price,v_block_time
    ) RETURNING id INTO v_position_id;

    v_remaining_quantity := p_token_amount;
    v_remaining_invested := p_sol_amount;
    v_realized_proceeds := 0;
    v_total_fees := p_fee_sol;
    v_gross_pnl := 0;
    v_net_pnl := -p_fee_sol;
    v_net_pct := (-p_fee_sol / p_sol_amount) * 100;
    v_expected_exit := p_sol_amount;
    v_closed := false;
    v_result_status := 'open';
  ELSIF v_order.side = 'sell' THEN
    SELECT * INTO v_position
      FROM sniper.positions p
     WHERE p.telegram_id = v_order.telegram_id AND p.wallet_id = v_wallet_id
       AND p.mint = v_order.mint AND p.status IN ('open','parked')
     ORDER BY p.opened_at DESC LIMIT 1 FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'live_position_not_open'; END IF;
    IF p_token_amount > v_position.quantity THEN RAISE EXCEPTION 'live_fill_exceeds_position_quantity'; END IF;

    v_allocated_cost := v_position.invested_sol * (p_token_amount / v_position.quantity);
    v_remaining_quantity := v_position.quantity - p_token_amount;
    v_remaining_invested := greatest(0,v_position.invested_sol - v_allocated_cost);
    v_realized_proceeds := coalesce(v_position.realized_proceeds_sol,0) + p_sol_amount;
    v_initial_invested := coalesce(v_position.initial_invested_sol,v_position.invested_sol);
    v_total_fees := coalesce(v_position.total_fees_sol,0) + p_fee_sol;
    v_closed := v_remaining_quantity = 0;
    v_expected_exit := CASE WHEN v_closed THEN 0
      ELSE v_remaining_quantity * coalesce(v_position.last_mark_price,v_position.entry_price) END;
    v_gross_pnl := v_realized_proceeds + v_expected_exit - v_initial_invested;
    v_net_pnl := v_gross_pnl - v_total_fees;
    v_net_pct := CASE WHEN v_initial_invested > 0 THEN (v_net_pnl / v_initial_invested) * 100 ELSE 0 END;
    v_position_id := v_position.id;
    v_result_status := CASE WHEN v_closed THEN 'closed'
      WHEN v_position.status = 'parked' THEN 'parked' ELSE 'open' END;

    UPDATE sniper.positions SET
      quantity = v_remaining_quantity, invested_sol = v_remaining_invested,
      realized_proceeds_sol = v_realized_proceeds, expected_exit_sol = v_expected_exit,
      gross_pnl_sol = v_gross_pnl, total_fees_sol = v_total_fees,
      net_pnl_sol = v_net_pnl, net_pnl_pct = v_net_pct,
      last_exit_order_id = p_order_id, status = v_result_status,
      closed_at = CASE WHEN v_closed THEN v_block_time ELSE NULL END,
      close_reason = CASE WHEN v_closed THEN coalesce(v_order.exit_reason,'unspecified') ELSE close_reason END,
      updated_at = pg_catalog.now()
    WHERE id = v_position_id;
  ELSE
    RAISE EXCEPTION 'invalid_live_order_side';
  END IF;

  INSERT INTO sniper.live_order_fills (
    order_id,position_id,telegram_id,wallet_id,mint,side,
    token_amount,sol_amount,fee_sol,price_sol,chain_slot,block_time
  ) VALUES (
    p_order_id,v_position_id,v_order.telegram_id,v_wallet_id,v_order.mint,v_order.side,
    p_token_amount,p_sol_amount,p_fee_sol,v_price,
    coalesce(p_chain_slot,v_order.chain_slot),v_block_time
  );

  RETURN pg_catalog.jsonb_build_object(
    'orderId',p_order_id,'positionId',v_position_id,'side',v_order.side,
    'status',v_result_status,'tokenAmount',p_token_amount,'solAmount',p_sol_amount,
    'priceSol',v_price,'feeSol',p_fee_sol,'remainingQuantity',v_remaining_quantity,
    'remainingInvestedSol',v_remaining_invested,'expectedExitSol',v_expected_exit,
    'grossPnlSol',v_gross_pnl,'netPnlSol',v_net_pnl,'netPnlPct',v_net_pct
  );
END;
$function$;
