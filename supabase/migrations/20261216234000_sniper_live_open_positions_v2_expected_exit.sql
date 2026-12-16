-- Extended live position snapshot for conservative SELL fee-floor checks.
-- Keep the existing RPC unchanged for other clients.
CREATE OR REPLACE FUNCTION public.sniper_live_open_positions_v2()
RETURNS TABLE(
  position_id uuid,
  telegram_id bigint,
  wallet_id uuid,
  mint text,
  quantity numeric,
  invested_sol numeric,
  initial_invested_sol numeric,
  realized_proceeds_sol numeric,
  entry_price numeric,
  last_mark_price numeric,
  last_price_sol numeric,
  last_mark_at timestamp with time zone,
  last_movement_at timestamp with time zone,
  opened_at timestamp with time zone,
  total_fees_sol numeric,
  net_pnl_pct numeric,
  take_profit_pct numeric,
  stop_loss_pct numeric,
  idle_exit_seconds integer,
  min_price_move_pct numeric,
  max_slippage_bps integer,
  live_armed boolean,
  enabled boolean,
  mode text,
  last_exit_order_id uuid,
  peak_net_pnl_pct numeric,
  trailing_distance_pct numeric,
  expected_exit_sol numeric
)
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $function$
  SELECT op.*, p.expected_exit_sol
    FROM public.sniper_live_open_positions() AS op
    JOIN sniper.positions AS p ON p.id = op.position_id;
$function$;

COMMENT ON FUNCTION public.sniper_live_open_positions_v2()
IS 'Live exit worker snapshot with expected_exit_sol for conservative SELL fee-floor checks.';
