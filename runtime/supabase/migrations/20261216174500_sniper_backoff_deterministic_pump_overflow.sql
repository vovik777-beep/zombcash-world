CREATE OR REPLACE FUNCTION public.sniper_live_exit_retry_allowed(p_order_id uuid, p_cooldown_seconds integer DEFAULT 30)
 RETURNS boolean
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE
  v_status text;
  v_side text;
  v_created_at timestamptz;
  v_updated_at timestamptz;
  v_error_code text;
BEGIN
  IF p_order_id IS NULL THEN RETURN true; END IF;
  SELECT o.status,o.side,o.created_at,o.updated_at,o.error_code
    INTO v_status,v_side,v_created_at,v_updated_at,v_error_code
    FROM sniper.live_orders o WHERE o.id=p_order_id;
  IF NOT FOUND OR v_side <> 'sell' THEN RETURN false; END IF;

  IF v_status = 'confirmed' THEN RETURN true; END IF;

  -- Pump 6024 is deterministic for the same malformed/unsupported route.
  -- Avoid a 5-second retry storm; allow a fresh attempt after a short pause.
  IF v_status = 'failed' THEN
    IF v_error_code = 'pump_program_overflow_6024_after_fresh_quote'
       AND v_updated_at > pg_catalog.now() - interval '45 seconds' THEN
      RETURN false;
    END IF;
    RETURN true;
  END IF;

  -- Unknown SELL retries require an expired recent-blockhash window.
  -- Caller verifies positive on-chain token balance; submit rechecks and caps it.
  IF v_status = 'unknown'
     AND v_created_at < pg_catalog.now() - interval '180 seconds' THEN
    RETURN true;
  END IF;

  RETURN false;
END;
$function$;