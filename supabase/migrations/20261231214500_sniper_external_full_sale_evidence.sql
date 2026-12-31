-- The full confirmed sale of an unambiguously identified position is accounting
-- evidence even if the RPC owner index is unavailable. This is NOT an assertion
-- that the wallet owns no other token accounts and must never authorize burn.
CREATE OR REPLACE FUNCTION public.sniper_live_position_apply_external_full_sale_evidence(
  p_position_id uuid, p_expected_quantity numeric, p_fills jsonb
) RETURNS jsonb LANGUAGE plpgsql SECURITY INVOKER SET search_path TO ''
AS $function$
BEGIN
  IF p_expected_quantity IS NULL OR p_expected_quantity<=0
    OR pg_catalog.jsonb_typeof(p_fills) IS DISTINCT FROM 'array'
    OR pg_catalog.jsonb_array_length(p_fills)<>1
    OR (p_fills->0->>'token_amount')::numeric IS DISTINCT FROM p_expected_quantity
  THEN RETURN pg_catalog.jsonb_build_object('applied',false,'reason','full_sale_evidence_required'); END IF;
  -- Existing RPC performs advisory locking, exact current ledger quantity,
  -- uniqueness, known-order exclusion and unsettled-order checks.
  RETURN public.sniper_live_position_apply_external_partial_sell_fills(
    p_position_id,p_expected_quantity,0,p_fills);
END;
$function$;
REVOKE ALL ON FUNCTION public.sniper_live_position_apply_external_full_sale_evidence(uuid,numeric,jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_position_apply_external_full_sale_evidence(uuid,numeric,jsonb) TO service_role;
