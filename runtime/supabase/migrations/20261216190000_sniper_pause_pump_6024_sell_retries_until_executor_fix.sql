-- Pump 6024 has remained deterministic across fresh PumpPortal quotes.
-- Stop creating repeated SELL orders until the PumpPortal account layout is fixed
-- and deliberately re-enabled by a later migration. Confirmed and unknown orders
-- retain their existing reconciliation behavior.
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
  v_error_code text;
BEGIN
  IF p_order_id IS NULL THEN RETURN true; END IF;

  SELECT o.status,o.side,o.created_at,o.error_code
    INTO v_status,v_side,v_created_at,v_error_code
    FROM sniper.live_orders o
   WHERE o.id=p_order_id;

  IF NOT FOUND OR v_side <> 'sell' THEN RETURN false; END IF;
  IF v_status = 'confirmed' THEN RETURN true; END IF;

  -- This failure is deterministic and has already caused a large retry storm.
  -- Keep the position open and require an explicit operator/code-fix release.
  IF v_status = 'failed'
     AND v_error_code = 'pump_program_overflow_6024_after_fresh_quote' THEN
    RETURN false;
  END IF;

  IF v_status = 'failed' THEN RETURN true; END IF;

  -- Unknown SELL retries still require an expired recent-blockhash window.
  -- The caller separately verifies positive on-chain token balance.
  IF v_status = 'unknown'
     AND v_created_at < pg_catalog.now() - interval '180 seconds' THEN
    RETURN true;
  END IF;

  RETURN false;
END;
$function$;