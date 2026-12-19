-- Preserve the existing live-position RPC contract while exposing the
-- execution route needed by the live exit policy. DEX positions are identified
-- by their durable dex_entry_orders link, not inferred from a missing field.
CREATE OR REPLACE FUNCTION public.sniper_live_open_positions_v3()
RETURNS TABLE(
  position_id uuid,
  telegram_id bigint,
  wallet_id uuid,
  mint text,
  execution_route text,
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
  SELECT
    op.position_id,
    op.telegram_id,
    op.wallet_id,
    op.mint,
    CASE WHEN EXISTS (
      SELECT 1
        FROM sniper.dex_entry_orders de
       WHERE de.order_id = p.entry_order_id
         AND de.telegram_id = p.telegram_id
         AND de.mint = p.mint
    ) THEN 'jupiter' ELSE 'pump' END AS execution_route,
    op.quantity,
    op.invested_sol,
    op.initial_invested_sol,
    op.realized_proceeds_sol,
    op.entry_price,
    op.last_mark_price,
    op.last_price_sol,
    op.last_mark_at,
    op.last_movement_at,
    op.opened_at,
    op.total_fees_sol,
    op.net_pnl_pct,
    op.take_profit_pct,
    op.stop_loss_pct,
    op.idle_exit_seconds,
    op.min_price_move_pct,
    op.max_slippage_bps,
    op.live_armed,
    op.enabled,
    op.mode,
    op.last_exit_order_id,
    op.peak_net_pnl_pct,
    op.trailing_distance_pct,
    p.expected_exit_sol
  FROM public.sniper_live_open_positions() AS op
  JOIN sniper.positions AS p ON p.id = op.position_id;
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_open_positions_v3() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_open_positions_v3() TO service_role;

COMMENT ON FUNCTION public.sniper_live_open_positions_v3()
IS 'Route-aware live position snapshot for exit policy; classifies DEX entries from dex_entry_orders.';
