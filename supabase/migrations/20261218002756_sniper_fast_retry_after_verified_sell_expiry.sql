SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '15s';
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
  v_updated_at timestamptz;
  v_signature text;
  v_cooldown_seconds integer := greatest(1, least(coalesce(p_cooldown_seconds, 30), 900));
BEGIN
  IF p_order_id IS NULL THEN RETURN true; END IF;

  SELECT o.status, o.side, o.created_at, o.error_code, o.updated_at, o.signature
    INTO v_status, v_side, v_created_at, v_error_code, v_updated_at, v_signature
    FROM sniper.live_orders o
   WHERE o.id = p_order_id;

  IF NOT FOUND OR v_side <> 'sell' THEN RETURN false; END IF;

  IF v_status = 'confirmed' THEN
    RETURN EXISTS (
      SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id = p_order_id
    );
  END IF;

  -- The reconciler has already waited 180s and observed no signature or
  -- getTransaction result. Do not make this terminal SELL wait the remainder
  -- of a generic 300s rejection cooldown. Re-preflight and balance checks
  -- remain mandatory in the caller; all other failure paths retain cooldown.
  IF v_status = 'failed'
     AND v_error_code = 'signature_absent_after_blockhash_expiry'
     AND v_signature IS NOT NULL THEN
    RETURN v_created_at <= pg_catalog.now() - interval '180 seconds'
       AND v_updated_at <= pg_catalog.now() - interval '5 seconds';
  END IF;

  IF v_status = 'failed'
     AND v_error_code = 'pump_program_overflow_6024_after_fresh_quote' THEN
    -- Automatic retries are allowed only after the caller's full cooldown;
    -- PR #176 adds fresh multi-pool simulation before any new broadcast.
    RETURN v_created_at <= pg_catalog.now()
      - pg_catalog.make_interval(secs => v_cooldown_seconds);
  END IF;

  IF v_status = 'failed' THEN
    RETURN v_created_at <= pg_catalog.now()
      - pg_catalog.make_interval(secs => v_cooldown_seconds);
  END IF;

  IF v_status = 'unknown'
     AND v_created_at < pg_catalog.now() - interval '180 seconds' THEN
    RETURN true;
  END IF;

  RETURN false;
END;
$function$
;
