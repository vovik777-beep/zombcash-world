-- Expose Social Only preference to the UI and default it explicitly to off.
CREATE OR REPLACE FUNCTION public.sniper_user_settings_get(p_telegram_id bigint)
 RETURNS jsonb
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
  select coalesce(
    (
      select pg_catalog.jsonb_build_object(
        'enabled', s.enabled,
        'mode', s.mode,
        'live_armed', s.live_armed,
        'paper_capital_sol', s.paper_capital_sol,
        'min_buy_count', s.min_buy_count,
        'min_price_move_pct', s.min_price_move_pct,
        'stop_loss_pct', s.stop_loss_pct,
        'idle_exit_seconds', s.idle_exit_seconds,
        'paper_fee_bps', s.paper_fee_bps,
        'paper_network_fee_sol', s.paper_network_fee_sol,
        'take_profit_pct', s.take_profit_pct,
        'max_trade_sol', s.max_trade_sol,
        'max_open_positions', s.max_open_positions,
        'max_daily_loss_sol', s.max_daily_loss_sol,
        'max_slippage_bps', s.max_slippage_bps,
        'buy_window_seconds', s.buy_window_seconds,
        'require_socials', s.require_socials
      )
      from sniper.user_settings s
      where s.telegram_id = p_telegram_id
      limit 1
    ),
    pg_catalog.jsonb_build_object(
      'enabled', false, 'mode', 'paper', 'live_armed', false,
      'paper_capital_sol', 10, 'min_buy_count', 3, 'min_price_move_pct', 0.2,
      'stop_loss_pct', 5, 'idle_exit_seconds', 60, 'paper_fee_bps', 100, 'paper_network_fee_sol', 0.00005,
      'take_profit_pct', 10,
      'max_trade_sol', 0.05, 'max_open_positions', 1,
      'max_daily_loss_sol', 0.10, 'max_slippage_bps', 300,
      'buy_window_seconds', 60,
      'require_socials', false
    )
  );
$function$
;
