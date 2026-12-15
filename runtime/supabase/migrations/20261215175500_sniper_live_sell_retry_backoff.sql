-- Prevent repeated deterministic SELL failures from hammering the same route.
-- Retry only terminal failed orders with exponential backoff; unresolved broadcast
-- states remain locked and are never made retryable by age alone.
CREATE OR REPLACE FUNCTION public.sniper_live_exit_retry_allowed(p_order_id uuid, p_cooldown_seconds integer DEFAULT 30)
 RETURNS boolean
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE
  v_status text;
  v_side text;
  v_mint text;
  v_error_code text;
  v_updated_at timestamptz;
  v_failures integer := 1;
  v_base_cooldown integer := greatest(5, least(coalesce(p_cooldown_seconds,30),300));
  v_cooldown integer;
BEGIN
  IF p_order_id IS NULL THEN RETURN true; END IF;
  SELECT o.status,o.side,o.mint,o.error_code,o.updated_at
    INTO v_status,v_side,v_mint,v_error_code,v_updated_at
    FROM sniper.live_orders o WHERE o.id=p_order_id;
  IF NOT FOUND OR v_side <> 'sell' THEN RETURN false; END IF;
  IF v_status='confirmed' THEN RETURN true; END IF;
  IF v_status='failed' THEN
    SELECT greatest(1,count(*)::integer) INTO v_failures
      FROM sniper.live_orders o
     WHERE o.mint=v_mint AND o.side='sell' AND o.status='failed'
       AND o.created_at >= pg_catalog.now()-interval '24 hours'
       AND (v_error_code IS NULL OR o.error_code=v_error_code);
    v_cooldown := least(900, v_base_cooldown * (2 ^ least(greatest(v_failures-1,0),4))::integer);
    RETURN v_updated_at <= pg_catalog.now()-pg_catalog.make_interval(secs=>v_cooldown);
  END IF;
  RETURN false;
END;
$function$;
