-- Technical-only Pre-Launch order preparation.
-- Reuses the canonical Live order_prepare transaction for wallet, armed-state,
-- max-size, open-slot, pending-order and idempotency checks. It adds no
-- token-quality/strategy filters and never broadcasts a transaction.
BEGIN;
SET LOCAL lock_timeout='3s';

CREATE OR REPLACE FUNCTION public.sniper_live_pre_launch_order_prepare(
  p_telegram_id bigint,
  p_client_order_id uuid,
  p_mint text,
  p_amount numeric
) RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_enabled boolean;
  v_create sniper.pre_launch_create_events%rowtype;
  v_order jsonb;
BEGIN
  IF p_telegram_id IS NULL OR p_client_order_id IS NULL
     OR p_mint IS NULL OR p_mint !~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'
     OR p_amount IS NULL OR p_amount <= 0 OR p_amount >= 1000000000 THEN
    RAISE EXCEPTION 'invalid_pre_launch_order_request';
  END IF;

  -- Global operator toggle: missing, malformed or disabled always fails closed.
  SELECT coalesce(
    (s.discovery_sources #>> '{pre_launch_entry,enabled}') = 'true',
    false
  ) INTO v_enabled
  FROM sniper.sniper_smart_money_source_settings s
  WHERE s.singleton = true
  FOR SHARE;
  IF NOT coalesce(v_enabled,false) THEN
    RAISE EXCEPTION 'pre_launch_entry_disabled';
  END IF;

  -- Only a CREATE confirmed on-chain and with a verified live Pump curve can
  -- be consumed. Serialize competing workers on this exact CREATE identity.
  SELECT * INTO v_create
  FROM sniper.pre_launch_create_events e
  WHERE e.mint = p_mint
    AND e.status IN ('curve_ready','queued')
    AND e.received_at >= clock_timestamp() - interval '10 minutes'
  ORDER BY e.received_at DESC, e.id DESC
  LIMIT 1
  FOR UPDATE;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'pre_launch_create_not_curve_ready';
  END IF;

  -- Keep the canonical Live lifecycle's technical/risk invariants and its
  -- idempotent order row. No discovery, token-quality, LP, momentum or
  -- cross-strategy candidate filters are evaluated here.
  v_order := public.sniper_live_order_prepare(
    p_telegram_id, p_client_order_id, p_mint, 'buy', p_amount, 'sol'
  );

  UPDATE sniper.pre_launch_create_events
  SET status = 'queued', updated_at = clock_timestamp()
  WHERE id = v_create.id
    AND status IN ('curve_ready','queued');

  RETURN v_order || jsonb_build_object(
    'preLaunchCreateId', v_create.id,
    'creationSignature', v_create.creation_signature,
    'creationSlot', v_create.creation_slot,
    'bondingCurve', v_create.bonding_curve,
    'eventAttribution', v_create.attribution
  );
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_pre_launch_order_prepare(bigint,uuid,text,numeric)
  FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_pre_launch_order_prepare(bigint,uuid,text,numeric)
  TO service_role;

NOTIFY pgrst, 'reload schema';
COMMIT;
