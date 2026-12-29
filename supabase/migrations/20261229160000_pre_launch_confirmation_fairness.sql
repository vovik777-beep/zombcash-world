-- Prevent inconclusive CREATE confirmations from monopolizing the newest-first inbox.
-- The retry delay never refreshes received_at and never relaxes the 30-second proof window.
BEGIN;
SET LOCAL lock_timeout='2s';
SET LOCAL statement_timeout='10s';

ALTER TABLE sniper.pre_launch_create_events
  ADD COLUMN IF NOT EXISTS confirmation_retry_after timestamptz;

COMMENT ON COLUMN sniper.pre_launch_create_events.confirmation_retry_after IS
  'Short retry cooldown for inconclusive chain confirmation; does not extend CREATE freshness.';

CREATE OR REPLACE FUNCTION public.sniper_pre_launch_create_pending(p_limit integer DEFAULT 100)
 RETURNS TABLE(mint text, creation_signature text, creation_slot bigint, bonding_curve text)
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
BEGIN
  IF NOT public.sniper_pre_launch_admission() THEN RETURN; END IF;

  RETURN QUERY
  SELECT e.mint, e.creation_signature, e.creation_slot, e.bonding_curve
  FROM sniper.pre_launch_create_events e
  WHERE e.status = 'observed'
    AND e.received_at >= clock_timestamp() - interval '30 seconds'
    AND (e.confirmation_retry_after IS NULL
         OR e.confirmation_retry_after <= clock_timestamp())
  ORDER BY e.received_at DESC, e.id DESC
  LIMIT greatest(1, least(coalesce(p_limit, 8), 8));
END;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_pre_launch_create_defer_batch(
  p_items jsonb,
  p_retry_seconds numeric DEFAULT 1.5
) RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_count integer := 0;
BEGIN
  IF p_items IS NULL
     OR pg_catalog.jsonb_typeof(p_items) IS DISTINCT FROM 'array' THEN
    RAISE EXCEPTION 'invalid_pre_launch_confirmation_defer';
  END IF;
  IF pg_catalog.jsonb_array_length(p_items) > 8
     OR p_retry_seconds IS NULL
     OR p_retry_seconds < 0.5 OR p_retry_seconds > 3.0 THEN
    RAISE EXCEPTION 'invalid_pre_launch_confirmation_defer';
  END IF;

  UPDATE sniper.pre_launch_create_events e
  SET confirmation_retry_after = clock_timestamp()
        + pg_catalog.make_interval(secs => p_retry_seconds::double precision),
      confirmation_error = pg_catalog.left(
        coalesce(nullif(pg_catalog.btrim(i.reason), ''), 'confirmation_inconclusive'), 160
      ),
      updated_at = clock_timestamp()
  FROM pg_catalog.jsonb_to_recordset(p_items)
    AS i(mint text, creation_signature text, creation_slot bigint, reason text)
  WHERE e.mint = i.mint
    AND e.creation_signature = i.creation_signature
    AND e.creation_slot = i.creation_slot
    AND e.status = 'observed'
    AND e.received_at >= clock_timestamp() - interval '30 seconds';

  GET DIAGNOSTICS v_count = ROW_COUNT;
  RETURN v_count;
END;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_pre_launch_create_confirm(
  p_mint text,
  p_creation_signature text,
  p_creation_slot bigint,
  p_status text,
  p_confirmation_slot bigint DEFAULT NULL::bigint,
  p_error text DEFAULT NULL::text
) RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_status text;
BEGIN
  IF p_status NOT IN ('confirmed','curve_ready','rejected') THEN
    RAISE EXCEPTION 'invalid_pre_launch_confirmation_status';
  END IF;
  IF p_status IN ('confirmed','curve_ready')
     AND (p_confirmation_slot IS NULL OR p_confirmation_slot <> p_creation_slot) THEN
    RAISE EXCEPTION 'pre_launch_confirmation_slot_mismatch';
  END IF;

  UPDATE sniper.pre_launch_create_events e
  SET status = CASE
        WHEN e.received_at >= clock_timestamp() - interval '30 seconds' THEN p_status
        ELSE 'rejected'
      END,
      confirmed_at = CASE
        WHEN e.received_at >= clock_timestamp() - interval '30 seconds'
             AND p_status IN ('confirmed','curve_ready') THEN clock_timestamp()
        ELSE NULL
      END,
      confirmation_slot = CASE
        WHEN e.received_at >= clock_timestamp() - interval '30 seconds' THEN p_confirmation_slot
        ELSE NULL
      END,
      confirmation_error = CASE
        WHEN e.received_at < clock_timestamp() - interval '30 seconds' THEN 'stale_over_30s'
        ELSE left(coalesce(p_error,''),160)
      END,
      confirmation_retry_after = NULL,
      updated_at = clock_timestamp()
  WHERE e.mint=p_mint AND e.creation_signature=p_creation_signature
    AND e.creation_slot=p_creation_slot AND e.status='observed'
  RETURNING e.status INTO v_status;

  RETURN jsonb_build_object('ok',v_status IS NOT NULL,'status',v_status);
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_pre_launch_create_pending(integer) FROM PUBLIC,anon,authenticated;
REVOKE ALL ON FUNCTION public.sniper_pre_launch_create_defer_batch(jsonb,numeric) FROM PUBLIC,anon,authenticated;
REVOKE ALL ON FUNCTION public.sniper_pre_launch_create_confirm(text,text,bigint,text,bigint,text) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_pre_launch_create_pending(integer) TO service_role;
GRANT EXECUTE ON FUNCTION public.sniper_pre_launch_create_defer_batch(jsonb,numeric) TO service_role;
GRANT EXECUTE ON FUNCTION public.sniper_pre_launch_create_confirm(text,text,bigint,text,bigint,text) TO service_role;

NOTIFY pgrst, 'reload schema';
COMMIT;
