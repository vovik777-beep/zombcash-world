-- Failed SELLs are retryable immediately; the on-chain token balance remains
-- the ultimate limit. Do not strand an exit behind a repeated-failure cooldown.
-- Unresolved broadcasts remain locked until their chain outcome is reconciled.
CREATE OR REPLACE FUNCTION public.sniper_live_exit_retry_allowed(p_order_id uuid, p_cooldown_seconds integer DEFAULT 30)
 RETURNS boolean
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE
  v_status text;
  v_side text;
BEGIN
  IF p_order_id IS NULL THEN RETURN true; END IF;
  SELECT o.status,o.side
    INTO v_status,v_side
    FROM sniper.live_orders o WHERE o.id=p_order_id;
  IF NOT FOUND OR v_side <> 'sell' THEN RETURN false; END IF;
  IF v_status IN ('failed','confirmed') THEN RETURN true; END IF;
  RETURN false;
END;
$function$;
