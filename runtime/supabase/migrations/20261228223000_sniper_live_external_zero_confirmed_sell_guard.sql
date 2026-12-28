-- Prevent zero-balance reconciliation from closing a position while a
-- different confirmed SELL still awaits its on-chain fill being applied.
-- This is intentionally limited to the external-zero close path.
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '15s';

CREATE OR REPLACE FUNCTION public.sniper_live_position_close_external_zero_balance(
  p_position_id uuid,
  p_order_id uuid,
  p_expected_quantity numeric,
  p_observed_raw_amount numeric,
  p_observed_decimals integer,
  p_chain_failure_verified boolean
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_order sniper.live_orders%rowtype;
  v_position sniper.positions%rowtype;
  v_initial_invested numeric;
  v_realized_proceeds numeric;
  v_total_fees numeric;
  v_gross_pnl numeric;
  v_net_pnl numeric;
  v_net_pct numeric;
BEGIN
  IF p_position_id IS NULL OR p_order_id IS NULL
     OR p_expected_quantity IS NULL OR p_expected_quantity <= 0
     OR p_observed_raw_amount IS DISTINCT FROM 0
     OR p_observed_decimals IS NULL OR p_observed_decimals < 0 OR p_observed_decimals > 18 THEN
    RAISE EXCEPTION 'invalid_external_zero_balance_reconciliation';
  END IF;

  SELECT * INTO v_order
  FROM sniper.live_orders
  WHERE id = p_order_id
  FOR UPDATE;
  IF NOT FOUND OR v_order.side <> 'sell' OR v_order.status <> 'failed' THEN
    RAISE EXCEPTION 'external_zero_balance_order_not_failed_sell';
  END IF;
  IF (v_order.signature IS NOT NULL) IS DISTINCT FROM coalesce(p_chain_failure_verified, false) THEN
    RAISE EXCEPTION 'external_zero_balance_chain_proof_mismatch';
  END IF;
  IF EXISTS (SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id = p_order_id) THEN
    RAISE EXCEPTION 'external_zero_balance_order_has_fill';
  END IF;

  SELECT * INTO v_position
  FROM sniper.positions
  WHERE id = p_position_id
  FOR UPDATE;
  IF NOT FOUND THEN RAISE EXCEPTION 'external_zero_balance_position_not_found'; END IF;

  IF v_position.status NOT IN ('open','sell_pending')
     OR v_position.last_exit_order_id IS DISTINCT FROM p_order_id
     OR v_position.telegram_id IS DISTINCT FROM v_order.telegram_id
     OR v_position.wallet_id IS DISTINCT FROM v_order.wallet_id
     OR v_position.mint IS DISTINCT FROM v_order.mint
     OR v_position.quantity IS DISTINCT FROM p_expected_quantity THEN
    RETURN pg_catalog.jsonb_build_object('closed', false, 'reason', 'position_changed');
  END IF;

  IF EXISTS (
    SELECT 1 FROM sniper.live_orders pending
    WHERE pending.wallet_id = v_position.wallet_id
      AND pending.mint = v_position.mint
      AND pending.id <> p_order_id
      AND pending.status IN ('prepared','broadcasting','submitted','unknown')
  ) THEN
    RETURN pg_catalog.jsonb_build_object('closed', false, 'reason', 'pending_order_exists');
  END IF;

  -- A different confirmed SELL is authoritative evidence of an executed
  -- transaction even if fill parsing/application has not completed yet.
  -- Leave the position intact; the normal fill reconciler owns that update.
  IF EXISTS (
    SELECT 1
    FROM sniper.live_orders confirmed_sell
    WHERE confirmed_sell.telegram_id = v_position.telegram_id
      AND confirmed_sell.wallet_id = v_position.wallet_id
      AND confirmed_sell.mint = v_position.mint
      AND confirmed_sell.side = 'sell'
      AND confirmed_sell.id <> p_order_id
      AND confirmed_sell.status = 'confirmed'
      AND confirmed_sell.signature IS NOT NULL
      AND confirmed_sell.signature <> ''
      AND NOT EXISTS (
        SELECT 1
        FROM sniper.live_order_fills f
        WHERE f.order_id = confirmed_sell.id
      )
  ) THEN
    RETURN pg_catalog.jsonb_build_object(
      'closed', false,
      'reason', 'confirmed_sell_fill_pending'
    );
  END IF;

  v_initial_invested := coalesce(v_position.initial_invested_sol, v_position.invested_sol, 0);
  v_realized_proceeds := coalesce(v_position.realized_proceeds_sol, 0);
  v_total_fees := coalesce(v_position.total_fees_sol, 0);
  v_gross_pnl := v_realized_proceeds - v_initial_invested;
  v_net_pnl := v_gross_pnl - v_total_fees;
  v_net_pct := CASE WHEN v_initial_invested > 0
    THEN (v_net_pnl / v_initial_invested) * 100 ELSE 0 END;

  INSERT INTO sniper.position_external_balance_reconciliations (
    position_id, order_id, telegram_id, wallet_id, mint,
    observed_raw_amount, observed_decimals, chain_failure_verified
  ) VALUES (
    v_position.id, v_order.id, v_position.telegram_id, v_position.wallet_id, v_position.mint,
    0, p_observed_decimals, coalesce(p_chain_failure_verified, false)
  )
  ON CONFLICT (position_id, order_id) DO NOTHING;

  UPDATE sniper.positions
  SET status = 'closed',
      quantity = 0,
      invested_sol = 0,
      expected_exit_sol = 0,
      gross_pnl_sol = v_gross_pnl,
      net_pnl_sol = v_net_pnl,
      net_pnl_pct = v_net_pct,
      closed_at = pg_catalog.now(),
      close_reason = 'external_balance_zero_reconciled',
      updated_at = pg_catalog.now()
  WHERE id = v_position.id;

  RETURN pg_catalog.jsonb_build_object(
    'closed', true,
    'positionId', v_position.id,
    'orderId', v_order.id,
    'closeReason', 'external_balance_zero_reconciled',
    'realizedProceedsSol', v_realized_proceeds,
    'netPnlSol', v_net_pnl
  );
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_position_close_external_zero_balance(uuid,uuid,numeric,numeric,integer,boolean) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_position_close_external_zero_balance(uuid,uuid,numeric,numeric,integer,boolean) TO service_role;

NOTIFY pgrst, 'reload schema';
