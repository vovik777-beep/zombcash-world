-- Scope SELL retry/recovery to the position's own entry cycle.
-- Keep access grants, route-specific exit settings and all position/order rows intact.
SET LOCAL lock_timeout = '3s';

CREATE OR REPLACE FUNCTION public.sniper_live_open_positions()
 RETURNS TABLE(position_id uuid, telegram_id bigint, wallet_id uuid, mint text, quantity numeric, invested_sol numeric, initial_invested_sol numeric, realized_proceeds_sol numeric, entry_price numeric, last_mark_price numeric, last_price_sol numeric, last_mark_at timestamp with time zone, last_movement_at timestamp with time zone, opened_at timestamp with time zone, total_fees_sol numeric, net_pnl_pct numeric, take_profit_pct numeric, stop_loss_pct numeric, idle_exit_seconds integer, min_price_move_pct numeric, max_slippage_bps integer, live_armed boolean, enabled boolean, mode text, last_exit_order_id uuid, peak_net_pnl_pct numeric, trailing_distance_pct numeric)
 LANGUAGE sql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
  SELECT p.id,p.telegram_id,p.wallet_id,p.mint,p.quantity,p.invested_sol,
         p.initial_invested_sol,p.realized_proceeds_sol,p.entry_price,
         p.last_mark_price,p.last_price_sol,p.last_mark_at,p.last_movement_at,
         p.opened_at,p.total_fees_sol,p.net_pnl_pct,s.take_profit_pct,
         s.stop_loss_pct,s.idle_exit_seconds,s.min_price_move_pct,
         s.max_slippage_bps,s.live_armed,s.enabled,s.mode,
         (SELECT o.id FROM sniper.live_orders o
           WHERE o.telegram_id=p.telegram_id AND o.wallet_id=p.wallet_id
             AND o.mint=p.mint AND o.side='sell'
             -- A new position must never inherit a prior completed exit.
             AND o.created_at >= coalesce(entry_order.created_at,p.opened_at)
           ORDER BY o.created_at DESC, o.id DESC LIMIT 1),
         p.peak_net_pnl_pct,public.sniper_adaptive_trailing_distance(p.peak_net_pnl_pct)
    FROM sniper.positions p
    LEFT JOIN sniper.live_orders entry_order ON entry_order.id=p.entry_order_id
    LEFT JOIN sniper.user_settings s ON s.telegram_id=p.telegram_id
   WHERE p.status IN ('open','parked') AND p.quantity>0;
$function$;

-- Fail transaction if any active or parked position still references a prior-cycle SELL.
DO $check$
BEGIN
  IF EXISTS (
    SELECT 1 FROM public.sniper_live_open_positions() op
    JOIN sniper.positions p ON p.id=op.position_id
    JOIN sniper.live_orders o ON o.id=op.last_exit_order_id
    LEFT JOIN sniper.live_orders e ON e.id=p.entry_order_id
    WHERE o.created_at < coalesce(e.created_at,p.opened_at)
  ) THEN
    RAISE EXCEPTION 'Prior-cycle SELL leaked into active-position snapshot';
  END IF;
END;
$check$;
