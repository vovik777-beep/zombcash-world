-- Keep Python's SELL reason allowlist and the authoritative SQL persistence gate in sync.
-- This adds one already-emitted exit reason; it does not change exit signals or thresholds.
BEGIN;
SET LOCAL lock_timeout='3s';
SET LOCAL statement_timeout='10s';

CREATE OR REPLACE FUNCTION public.sniper_live_order_set_exit_reason(p_order_id uuid, p_exit_reason text)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_updated integer;
BEGIN
  IF p_order_id IS NULL OR p_exit_reason IS NULL OR p_exit_reason NOT IN (
    'stop','take_profit','profit_lock','take_profit_stage_1','take_profit_stage_2',
    'trailing_profit_exit','flash_dump','stagnant','stagnant_negative_flow','dex_stagnant',
    'expired_unknown_sell_recovery','manual','parked_recovery','unspecified'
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

NOTIFY pgrst, 'reload schema';
COMMIT;
