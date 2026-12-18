-- Persist only the Live strategy controls that the current runtime actually reads.
-- This RPC deliberately cannot alter mode, enabled, or live_armed.
ALTER TABLE sniper.user_settings
  ADD COLUMN IF NOT EXISTS strategy_settings_updated_at timestamptz;

CREATE OR REPLACE FUNCTION public.sniper_user_settings_strategy_update(
  p_telegram_id bigint,
  p_settings jsonb
) RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = ''
AS $function$
DECLARE
  v_row sniper.user_settings%ROWTYPE;
  v_key text;
  v_value jsonb;
BEGIN
  IF p_telegram_id IS NULL OR p_telegram_id <= 0
     OR p_settings IS NULL OR pg_catalog.jsonb_typeof(p_settings) <> 'object'
     OR p_settings = '{}'::jsonb THEN
    RAISE EXCEPTION 'invalid_sniper_strategy_settings';
  END IF;

  FOR v_key, v_value IN SELECT key, value FROM pg_catalog.jsonb_each(p_settings)
  LOOP
    IF v_key NOT IN (
      'maxTradeSol','takeProfitPct','stopLossPct','maxOpenPositions',
      'maxDailyLossSol','maxSlippageBps','buyWindowSeconds','minBuyCount',
      'creatorPolicy','requireSocials','excludeMayhem',
      'minPriceMovePct','idleExitSeconds'
    ) THEN
      RAISE EXCEPTION 'unsupported_sniper_strategy_setting:%', v_key;
    END IF;
  END LOOP;

  IF p_settings ? 'maxTradeSol' AND
     (pg_catalog.jsonb_typeof(p_settings->'maxTradeSol') <> 'number'
      OR (p_settings->>'maxTradeSol')::numeric NOT BETWEEN 0.001 AND 10) THEN
    RAISE EXCEPTION 'invalid_max_trade_sol';
  END IF;
  IF p_settings ? 'takeProfitPct' AND
     (pg_catalog.jsonb_typeof(p_settings->'takeProfitPct') <> 'number'
      OR (p_settings->>'takeProfitPct')::numeric NOT BETWEEN 0 AND 500) THEN
    RAISE EXCEPTION 'invalid_take_profit_pct';
  END IF;
  IF p_settings ? 'stopLossPct' AND
     (pg_catalog.jsonb_typeof(p_settings->'stopLossPct') <> 'number'
      OR (p_settings->>'stopLossPct')::numeric NOT BETWEEN 0 AND 100) THEN
    RAISE EXCEPTION 'invalid_stop_loss_pct';
  END IF;
  IF p_settings ? 'maxOpenPositions' AND
     (pg_catalog.jsonb_typeof(p_settings->'maxOpenPositions') <> 'number'
      OR (p_settings->>'maxOpenPositions')::integer NOT BETWEEN 1 AND 20) THEN
    RAISE EXCEPTION 'invalid_max_open_positions';
  END IF;
  IF p_settings ? 'maxDailyLossSol' AND
     (pg_catalog.jsonb_typeof(p_settings->'maxDailyLossSol') <> 'number'
      OR (p_settings->>'maxDailyLossSol')::numeric NOT BETWEEN 0 AND 1000) THEN
    RAISE EXCEPTION 'invalid_max_daily_loss_sol';
  END IF;
  IF p_settings ? 'maxSlippageBps' AND
     (pg_catalog.jsonb_typeof(p_settings->'maxSlippageBps') <> 'number'
      OR (p_settings->>'maxSlippageBps')::integer NOT BETWEEN 1 AND 5000) THEN
    RAISE EXCEPTION 'invalid_max_slippage_bps';
  END IF;
  IF p_settings ? 'buyWindowSeconds' AND
     (pg_catalog.jsonb_typeof(p_settings->'buyWindowSeconds') <> 'number'
      OR (p_settings->>'buyWindowSeconds')::integer NOT BETWEEN 1 AND 300) THEN
    RAISE EXCEPTION 'invalid_buy_window_seconds';
  END IF;
  IF p_settings ? 'minBuyCount' AND
     (pg_catalog.jsonb_typeof(p_settings->'minBuyCount') <> 'number'
      OR (p_settings->>'minBuyCount')::integer NOT BETWEEN 1 AND 100) THEN
    RAISE EXCEPTION 'invalid_min_buy_count';
  END IF;
  IF p_settings ? 'creatorPolicy' AND
     (pg_catalog.jsonb_typeof(p_settings->'creatorPolicy') <> 'string'
      OR p_settings->>'creatorPolicy' NOT IN ('any','first','repeat')) THEN
    RAISE EXCEPTION 'invalid_creator_policy';
  END IF;
  IF p_settings ? 'requireSocials' AND pg_catalog.jsonb_typeof(p_settings->'requireSocials') <> 'boolean' THEN
    RAISE EXCEPTION 'invalid_require_socials';
  END IF;
  IF p_settings ? 'excludeMayhem' AND pg_catalog.jsonb_typeof(p_settings->'excludeMayhem') <> 'boolean' THEN
    RAISE EXCEPTION 'invalid_exclude_mayhem';
  END IF;
  IF p_settings ? 'minPriceMovePct' AND
     (pg_catalog.jsonb_typeof(p_settings->'minPriceMovePct') <> 'number'
      OR (p_settings->>'minPriceMovePct')::numeric NOT BETWEEN 0 AND 100) THEN
    RAISE EXCEPTION 'invalid_min_price_move_pct';
  END IF;
  IF p_settings ? 'idleExitSeconds' AND
     (pg_catalog.jsonb_typeof(p_settings->'idleExitSeconds') <> 'number'
      OR (p_settings->>'idleExitSeconds')::integer NOT BETWEEN 15 AND 3600) THEN
    RAISE EXCEPTION 'invalid_idle_exit_seconds';
  END IF;

  INSERT INTO sniper.user_settings(telegram_id)
  VALUES (p_telegram_id)
  ON CONFLICT (telegram_id) DO NOTHING;

  UPDATE sniper.user_settings SET
    max_trade_sol = CASE WHEN p_settings ? 'maxTradeSol' THEN (p_settings->>'maxTradeSol')::numeric ELSE max_trade_sol END,
    take_profit_pct = CASE WHEN p_settings ? 'takeProfitPct' THEN (p_settings->>'takeProfitPct')::numeric ELSE take_profit_pct END,
    stop_loss_pct = CASE WHEN p_settings ? 'stopLossPct' THEN (p_settings->>'stopLossPct')::numeric ELSE stop_loss_pct END,
    max_open_positions = CASE WHEN p_settings ? 'maxOpenPositions' THEN (p_settings->>'maxOpenPositions')::integer ELSE max_open_positions END,
    max_daily_loss_sol = CASE WHEN p_settings ? 'maxDailyLossSol' THEN (p_settings->>'maxDailyLossSol')::numeric ELSE max_daily_loss_sol END,
    max_slippage_bps = CASE WHEN p_settings ? 'maxSlippageBps' THEN (p_settings->>'maxSlippageBps')::integer ELSE max_slippage_bps END,
    buy_window_seconds = CASE WHEN p_settings ? 'buyWindowSeconds' THEN (p_settings->>'buyWindowSeconds')::integer ELSE buy_window_seconds END,
    min_buy_count = CASE WHEN p_settings ? 'minBuyCount' THEN (p_settings->>'minBuyCount')::integer ELSE min_buy_count END,
    creator_policy = CASE WHEN p_settings ? 'creatorPolicy' THEN p_settings->>'creatorPolicy' ELSE creator_policy END,
    require_socials = CASE WHEN p_settings ? 'requireSocials' THEN (p_settings->>'requireSocials')::boolean ELSE require_socials END,
    exclude_mayhem = CASE WHEN p_settings ? 'excludeMayhem' THEN (p_settings->>'excludeMayhem')::boolean ELSE exclude_mayhem END,
    min_price_move_pct = CASE WHEN p_settings ? 'minPriceMovePct' THEN (p_settings->>'minPriceMovePct')::numeric ELSE min_price_move_pct END,
    idle_exit_seconds = CASE WHEN p_settings ? 'idleExitSeconds' THEN (p_settings->>'idleExitSeconds')::integer ELSE idle_exit_seconds END,
    strategy_settings_updated_at = pg_catalog.now(),
    updated_at = pg_catalog.now()
  WHERE telegram_id = p_telegram_id
  RETURNING * INTO v_row;

  RETURN pg_catalog.jsonb_build_object(
    'maxTradeSol',v_row.max_trade_sol,
    'takeProfitPct',v_row.take_profit_pct,
    'stopLossPct',v_row.stop_loss_pct,
    'maxOpenPositions',v_row.max_open_positions,
    'maxDailyLossSol',v_row.max_daily_loss_sol,
    'maxSlippageBps',v_row.max_slippage_bps,
    'buyWindowSeconds',v_row.buy_window_seconds,
    'minBuyCount',v_row.min_buy_count,
    'creatorPolicy',v_row.creator_policy,
    'requireSocials',v_row.require_socials,
    'excludeMayhem',v_row.exclude_mayhem,
    'minPriceMovePct',v_row.min_price_move_pct,
    'idleExitSeconds',v_row.idle_exit_seconds,
    'updatedAt',v_row.strategy_settings_updated_at
  );
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_user_settings_strategy_update(bigint,jsonb) FROM public;
REVOKE ALL ON FUNCTION public.sniper_user_settings_strategy_update(bigint,jsonb) FROM anon;
REVOKE ALL ON FUNCTION public.sniper_user_settings_strategy_update(bigint,jsonb) FROM authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_user_settings_strategy_update(bigint,jsonb) TO service_role;

CREATE OR REPLACE FUNCTION public.sniper_user_settings_get(p_telegram_id bigint)
RETURNS jsonb
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = ''
AS $function$
  SELECT COALESCE(
    (SELECT pg_catalog.jsonb_build_object(
      'enabled',s.enabled,'mode',s.mode,'live_armed',s.live_armed,
      'paper_capital_sol',s.paper_capital_sol,'min_buy_count',s.min_buy_count,
      'min_price_move_pct',s.min_price_move_pct,'stop_loss_pct',s.stop_loss_pct,
      'idle_exit_seconds',s.idle_exit_seconds,'paper_fee_bps',s.paper_fee_bps,
      'paper_network_fee_sol',s.paper_network_fee_sol,'take_profit_pct',s.take_profit_pct,
      'max_trade_sol',s.max_trade_sol,'max_open_positions',s.max_open_positions,
      'max_daily_loss_sol',s.max_daily_loss_sol,'max_slippage_bps',s.max_slippage_bps,
      'buy_window_seconds',s.buy_window_seconds,'require_socials',s.require_socials,
      'exclude_mayhem',s.exclude_mayhem,'creator_policy',s.creator_policy,
      'strategy_settings_updated_at',s.strategy_settings_updated_at)
     FROM sniper.user_settings s WHERE s.telegram_id=p_telegram_id LIMIT 1),
    pg_catalog.jsonb_build_object(
      'enabled',false,'mode','paper','live_armed',false,'paper_capital_sol',10,
      'min_buy_count',3,'min_price_move_pct',0.2,'stop_loss_pct',5,
      'idle_exit_seconds',60,'paper_fee_bps',100,'paper_network_fee_sol',0.00005,
      'take_profit_pct',10,'max_trade_sol',0.05,'max_open_positions',1,
      'max_daily_loss_sol',0.10,'max_slippage_bps',300,'buy_window_seconds',60,
      'require_socials',false,'exclude_mayhem',true,'creator_policy','any',
      'strategy_settings_updated_at',NULL)
  );
$function$;

REVOKE ALL ON FUNCTION public.sniper_user_settings_get(bigint) FROM public;
REVOKE ALL ON FUNCTION public.sniper_user_settings_get(bigint) FROM anon;
REVOKE ALL ON FUNCTION public.sniper_user_settings_get(bigint) FROM authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_user_settings_get(bigint) TO service_role;
