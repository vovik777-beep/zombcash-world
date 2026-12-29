-- Persist the latest outcome/reason for each Pre-Launch claim.
-- Keep the existing 30-second claim lease and all admission/trading rules unchanged.
BEGIN;
SET LOCAL lock_timeout='3s';
SET LOCAL statement_timeout='10s';

ALTER TABLE sniper.pre_launch_create_claims
  ADD COLUMN IF NOT EXISTS last_outcome text,
  ADD COLUMN IF NOT EXISTS last_reason text,
  ADD COLUMN IF NOT EXISTS last_details jsonb NOT NULL DEFAULT '{}'::jsonb,
  ADD COLUMN IF NOT EXISTS last_outcome_at timestamptz;

COMMENT ON COLUMN sniper.pre_launch_create_claims.last_outcome IS
  'Latest diagnostic outcome for this create/user claim; does not determine BUY eligibility.';
COMMENT ON COLUMN sniper.pre_launch_create_claims.last_reason IS
  'Latest bounded diagnostic reason code for this create/user claim.';
COMMENT ON COLUMN sniper.pre_launch_create_claims.last_details IS
  'Small allowlisted diagnostic context; never stores secrets or raw RPC payloads.';

CREATE OR REPLACE FUNCTION public.sniper_pre_launch_claim_record_diagnostic(
  p_create_id bigint,
  p_telegram_id bigint,
  p_outcome text,
  p_reason text DEFAULT NULL,
  p_details jsonb DEFAULT '{}'::jsonb
) RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_details jsonb := coalesce(p_details, '{}'::jsonb);
BEGIN
  IF p_create_id IS NULL OR p_telegram_id IS NULL
     OR p_outcome IS NULL
     OR p_outcome NOT IN (
       'order_created','processed_no_order','guard_rejected','deferred',
       'preflight_error','preflight_timeout','handoff_error','stale_drop'
     ) THEN
    RAISE EXCEPTION 'invalid_pre_launch_claim_diagnostic';
  END IF;
  IF pg_catalog.jsonb_typeof(v_details) <> 'object'
     OR pg_catalog.octet_length(v_details::text) > 2048 THEN
    RAISE EXCEPTION 'invalid_pre_launch_claim_diagnostic_details';
  END IF;

  UPDATE sniper.pre_launch_create_claims
  SET last_outcome=p_outcome,
      last_reason=pg_catalog.left(pg_catalog.nullif(pg_catalog.btrim(coalesce(p_reason,'')),''),160),
      last_details=v_details,
      last_outcome_at=pg_catalog.clock_timestamp()
  WHERE create_id=p_create_id AND telegram_id=p_telegram_id
    AND completed_at IS NULL;
  RETURN FOUND;
END;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_pre_launch_claim_complete_diagnostic(
  p_create_id bigint,
  p_telegram_id bigint,
  p_order_id uuid,
  p_outcome text,
  p_reason text DEFAULT NULL,
  p_details jsonb DEFAULT '{}'::jsonb
) RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_details jsonb := coalesce(p_details, '{}'::jsonb);
BEGIN
  IF p_create_id IS NULL OR p_telegram_id IS NULL
     OR p_outcome IS NULL
     OR p_outcome NOT IN (
       'order_created','processed_no_order','guard_rejected','deferred',
       'preflight_error','preflight_timeout','handoff_error','stale_drop'
     ) THEN
    RAISE EXCEPTION 'invalid_pre_launch_claim_diagnostic';
  END IF;
  IF pg_catalog.jsonb_typeof(v_details) <> 'object'
     OR pg_catalog.octet_length(v_details::text) > 2048 THEN
    RAISE EXCEPTION 'invalid_pre_launch_claim_diagnostic_details';
  END IF;

  UPDATE sniper.pre_launch_create_claims
  SET completed_at=pg_catalog.clock_timestamp(),
      order_id=p_order_id,
      last_outcome=p_outcome,
      last_reason=pg_catalog.left(pg_catalog.nullif(pg_catalog.btrim(coalesce(p_reason,'')),''),160),
      last_details=v_details,
      last_outcome_at=pg_catalog.clock_timestamp()
  WHERE create_id=p_create_id AND telegram_id=p_telegram_id
    AND completed_at IS NULL;
  RETURN FOUND;
END;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_pre_launch_claim_release_diagnostic(
  p_create_id bigint,
  p_telegram_id bigint,
  p_outcome text,
  p_reason text DEFAULT NULL,
  p_details jsonb DEFAULT '{}'::jsonb
) RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_details jsonb := coalesce(p_details, '{}'::jsonb);
BEGIN
  IF p_create_id IS NULL OR p_telegram_id IS NULL
     OR p_outcome IS NULL
     OR p_outcome NOT IN (
       'order_created','processed_no_order','guard_rejected','deferred',
       'preflight_error','preflight_timeout','handoff_error','stale_drop'
     ) THEN
    RAISE EXCEPTION 'invalid_pre_launch_claim_diagnostic';
  END IF;
  IF pg_catalog.jsonb_typeof(v_details) <> 'object'
     OR pg_catalog.octet_length(v_details::text) > 2048 THEN
    RAISE EXCEPTION 'invalid_pre_launch_claim_diagnostic_details';
  END IF;

  -- Keep the claim row as the latest diagnostic record, but make it immediately
  -- eligible for the same retry path that the old DELETE-based release allowed.
  UPDATE sniper.pre_launch_create_claims
  SET claimed_at=pg_catalog.clock_timestamp()-interval '31 seconds',
      order_id=NULL,
      last_outcome=p_outcome,
      last_reason=pg_catalog.left(pg_catalog.nullif(pg_catalog.btrim(coalesce(p_reason,'')),''),160),
      last_details=v_details,
      last_outcome_at=pg_catalog.clock_timestamp()
  WHERE create_id=p_create_id AND telegram_id=p_telegram_id
    AND completed_at IS NULL;
  RETURN FOUND;
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_pre_launch_claim_record_diagnostic(bigint,bigint,text,text,jsonb) FROM PUBLIC,anon,authenticated;
REVOKE ALL ON FUNCTION public.sniper_pre_launch_claim_complete_diagnostic(bigint,bigint,uuid,text,text,jsonb) FROM PUBLIC,anon,authenticated;
REVOKE ALL ON FUNCTION public.sniper_pre_launch_claim_release_diagnostic(bigint,bigint,text,text,jsonb) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_pre_launch_claim_record_diagnostic(bigint,bigint,text,text,jsonb) TO service_role;
GRANT EXECUTE ON FUNCTION public.sniper_pre_launch_claim_complete_diagnostic(bigint,bigint,uuid,text,text,jsonb) TO service_role;
GRANT EXECUTE ON FUNCTION public.sniper_pre_launch_claim_release_diagnostic(bigint,bigint,text,text,jsonb) TO service_role;

NOTIFY pgrst, 'reload schema';
COMMIT;
