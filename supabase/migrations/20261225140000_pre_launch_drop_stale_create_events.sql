-- Drop stale Pre-Launch CREATEs before they enter the confirmation worker queue.
-- Only events received within the 15-second execution window may be returned.
BEGIN;
SET LOCAL lock_timeout='3s';

CREATE OR REPLACE FUNCTION public.sniper_pre_launch_create_pending(p_limit integer DEFAULT 100)
RETURNS TABLE(mint text, creation_signature text, creation_slot bigint, bonding_curve text)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
BEGIN
  -- Expire old observed events in the inbox. They must never consume RPC
  -- confirmation work after the same 15-second freshness limit used by BUY.
  UPDATE sniper.pre_launch_create_events e
  SET status = 'rejected',
      confirmation_error = 'stale_over_15s',
      updated_at = clock_timestamp()
  WHERE e.status = 'observed'
    AND e.received_at < clock_timestamp() - interval '15 seconds';

  -- Newest-first keeps the freshest CREATEs at the front of a bounded batch.
  RETURN QUERY
  SELECT e.mint, e.creation_signature, e.creation_slot, e.bonding_curve
  FROM sniper.pre_launch_create_events e
  WHERE e.status = 'observed'
    AND e.received_at >= clock_timestamp() - interval '15 seconds'
  ORDER BY e.received_at DESC, e.id DESC
  LIMIT greatest(1, least(coalesce(p_limit, 100), 100));
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_pre_launch_create_pending(integer) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_pre_launch_create_pending(integer) TO service_role;
NOTIFY pgrst, 'reload schema';

COMMIT;
