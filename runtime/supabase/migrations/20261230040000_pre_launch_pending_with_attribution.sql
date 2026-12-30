-- Return the stored Shrine launchpad attribution to the confirmation worker.
-- This is a read-only, service-role-only RPC; the original pending RPC remains intact.
BEGIN;
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '10s';

CREATE OR REPLACE FUNCTION public.sniper_pre_launch_create_pending_with_attribution(
  p_limit integer DEFAULT 8
)
RETURNS TABLE(
  mint text,
  creation_signature text,
  creation_slot bigint,
  bonding_curve text,
  attribution jsonb
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
BEGIN
  IF NOT public.sniper_pre_launch_admission() THEN
    RETURN;
  END IF;

  RETURN QUERY
  SELECT
    e.mint,
    e.creation_signature,
    e.creation_slot,
    e.bonding_curve,
    COALESCE(e.attribution, '{}'::jsonb)
  FROM sniper.pre_launch_create_events e
  WHERE e.status = 'observed'
    AND e.received_at >= clock_timestamp() - interval '30 seconds'
    AND (
      e.confirmation_retry_after IS NULL
      OR e.confirmation_retry_after <= clock_timestamp()
    )
  ORDER BY e.received_at DESC, e.id DESC
  LIMIT greatest(1, least(coalesce(p_limit, 8), 8));
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_pre_launch_create_pending_with_attribution(integer)
  FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_pre_launch_create_pending_with_attribution(integer)
  TO service_role;

NOTIFY pgrst, 'reload schema';
COMMIT;
