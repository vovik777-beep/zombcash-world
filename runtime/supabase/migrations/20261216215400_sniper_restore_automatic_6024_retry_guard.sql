-- Restore the automatic Pump 6024 retry pause. Explicit owner-requested
-- manual retries remain available through sniper_live_manual_exit_retry_allowed.
CREATE OR REPLACE FUNCTION public.sniper_live_exit_retry_allowed(
  p_order_id uuid,
  p_cooldown_seconds integer DEFAULT 30
)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $function$
DECLARE
  v_status text;
  v_side text;
  v_created_at timestamptz;
  v_error_code text;
BEGIN
  IF p_order_id IS NULL THEN RETURN true; END IF;

  SELECT o.status, o.side, o.created_at, o.error_code
    INTO v_status, v_side, v_created_at, v_error_code
    FROM sniper.live_orders o
   WHERE o.id = p_order_id;

  IF NOT FOUND OR v_side <> 'sell' THEN RETURN false; END IF;

  IF v_status = 'confirmed' THEN
    RETURN EXISTS (
      SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id = p_order_id
    );
  END IF;

  IF v_status = 'failed'
     AND v_error_code = 'pump_program_overflow_6024_after_fresh_quote' THEN
    RETURN false;
  END IF;

  IF v_status = 'failed' THEN RETURN true; END IF;

  IF v_status = 'unknown'
     AND v_created_at < pg_catalog.now() - interval '180 seconds' THEN
    RETURN true;
  END IF;

  RETURN false;
END;
$function$;

COMMENT ON FUNCTION public.sniper_live_exit_retry_allowed(uuid, integer) IS
'Blocks automatic retry for Pump 6024 SELL failures; explicit owner-requested manual retry uses a separate RPC after fresh balance and unsigned simulation checks.';
