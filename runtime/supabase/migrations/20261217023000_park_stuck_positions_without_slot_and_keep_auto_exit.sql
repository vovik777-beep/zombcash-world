CREATE OR REPLACE FUNCTION public.sniper_live_open_positions()
 RETURNS TABLE(position_id uuid, telegram_id bigint, wallet_id uuid, mint text, quantity numeric, invested_sol numeric, initial_invested_sol numeric, realized_proceeds_sol numeric, entry_price numeric, last_mark_price numeric, last_price_sol numeric, last_mark_at timestamptz, last_movement_at timestamptz, opened_at timestamptz, total_fees_sol numeric, net_pnl_pct numeric, take_profit_pct numeric, stop_loss_pct numeric, idle_exit_seconds integer, min_price_move_pct numeric, max_slippage_bps integer, live_armed boolean, enabled boolean, mode text, last_exit_order_id uuid, peak_net_pnl_pct numeric, trailing_distance_pct numeric)
 LANGUAGE sql SECURITY DEFINER SET search_path TO ''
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
           ORDER BY o.created_at DESC LIMIT 1),
         p.peak_net_pnl_pct,public.sniper_adaptive_trailing_distance(p.peak_net_pnl_pct)
    FROM sniper.positions p
    LEFT JOIN sniper.user_settings s ON s.telegram_id=p.telegram_id
   WHERE p.status IN ('open','parked') AND p.quantity>0;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_live_position_park_after_exit_failure(
  p_position_id uuid,
  p_reason text DEFAULT 'automatic_exit_failure'
) RETURNS boolean
 LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $function$
DECLARE
  v_updated integer;
BEGIN
  IF p_position_id IS NULL THEN RETURN false; END IF;
  UPDATE sniper.positions p
     SET status='parked',
         parked_at=pg_catalog.now(),
         parked_reason=left(coalesce(nullif(p_reason,''),'automatic_exit_failure'),120),
         updated_at=pg_catalog.now()
   WHERE p.id=p_position_id
     AND p.status='open'
     AND p.quantity>0
     AND NOT EXISTS (
       SELECT 1 FROM sniper.live_orders o
        WHERE o.telegram_id=p.telegram_id AND o.wallet_id=p.wallet_id
          AND o.mint=p.mint AND o.side='sell'
          AND o.status IN ('prepared','broadcasting','submitted','unknown')
     )
     AND NOT EXISTS (
       SELECT 1 FROM sniper.live_orders o
        WHERE o.telegram_id=p.telegram_id AND o.wallet_id=p.wallet_id
          AND o.mint=p.mint AND o.side='sell' AND o.status='confirmed'
          AND NOT EXISTS (SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id)
     );
  GET DIAGNOSTICS v_updated=ROW_COUNT;
  RETURN v_updated=1;
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_position_park_after_exit_failure(uuid,text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.sniper_live_position_park_after_exit_failure(uuid,text) TO service_role;
