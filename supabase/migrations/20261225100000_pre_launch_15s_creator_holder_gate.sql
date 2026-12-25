-- Enforce the requested Pre-Launch gates only:
-- CREATE must be no older than 15 seconds from first source receipt,
-- and no creator-owned token balance decrease may occur after first CREATE receipt (runtime RPC gate).
BEGIN;
SET LOCAL lock_timeout='3s';

CREATE OR REPLACE FUNCTION public.sniper_pre_launch_ready_targets(p_limit integer DEFAULT 20)
RETURNS TABLE(create_id bigint, mint text, creation_signature text, creation_slot bigint,
              bonding_curve text, creator text, attribution jsonb, telegram_id bigint, max_trade_sol numeric)
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $function$
BEGIN
  RETURN QUERY
  WITH eligible AS (
    SELECT e.id AS create_id, e.mint, e.creation_signature, e.creation_slot,
           e.bonding_curve, e.creator,
           coalesce(e.attribution, '{}'::jsonb) ||
             jsonb_build_object('exclude_mayhem', coalesce(u.exclude_mayhem, true),
                                'create_received_at', e.received_at) AS attribution,
           u.telegram_id, u.max_trade_sol
    FROM sniper.pre_launch_create_events e
    JOIN sniper.user_settings u
      ON u.enabled IS TRUE AND u.mode='live' AND u.live_armed IS TRUE
    JOIN LATERAL (
      SELECT w.id FROM sniper.wallets w
      WHERE w.telegram_id=u.telegram_id
        AND w.status='active' AND w.custody_mode='managed'
        AND w.vault_secret_id IS NOT NULL
      ORDER BY w.created_at DESC LIMIT 1
    ) w ON TRUE
    WHERE e.status IN ('curve_ready','queued')
      AND e.received_at >= clock_timestamp()-interval '15 seconds'
      AND u.max_trade_sol > 0
      AND NOT EXISTS (
        SELECT 1 FROM sniper.pre_launch_create_claims existing
        WHERE existing.create_id=e.id AND existing.telegram_id=u.telegram_id
          AND (existing.completed_at IS NOT NULL
               OR existing.claimed_at >= clock_timestamp()-interval '30 seconds')
      )
    ORDER BY e.received_at, e.id, u.telegram_id
    LIMIT greatest(1,least(coalesce(p_limit,20),100))
  ), claimed AS (
    INSERT INTO sniper.pre_launch_create_claims AS plc(create_id,telegram_id)
    SELECT eligible.create_id,eligible.telegram_id FROM eligible
    ON CONFLICT ON CONSTRAINT pre_launch_create_claims_pkey DO UPDATE
      SET claimed_at=clock_timestamp()
      WHERE plc.completed_at IS NULL
        AND plc.claimed_at < clock_timestamp()-interval '30 seconds'
    RETURNING plc.create_id AS claimed_create_id, plc.telegram_id AS claimed_telegram_id
  )
  SELECT e.create_id,e.mint,e.creation_signature,e.creation_slot,
         e.bonding_curve,e.creator,e.attribution,e.telegram_id,e.max_trade_sol
  FROM eligible e JOIN claimed c
    ON c.claimed_create_id=e.create_id AND c.claimed_telegram_id=e.telegram_id;
END;
$function$;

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
  FROM public.sniper_smart_money_source_settings s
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
    AND e.received_at >= clock_timestamp() - interval '15 seconds'
  ORDER BY e.received_at DESC, e.id DESC
  LIMIT 1
  FOR UPDATE;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'pre_launch_create_not_curve_ready';
  END IF;

  -- Keep the canonical Live lifecycle's technical/risk invariants and its
  -- idempotent order row. No discovery, token-quality, LP, momentum or
  -- cross-strategy candidate filters are evaluated here.
  -- Transaction-local authorization is issued only after the global
  -- switch and confirmed CREATE/curve checks above. It skips only ordinary
  -- strategy signal/pressure filters in the canonical Live order function.
  PERFORM pg_catalog.set_config('app.sniper_pre_launch_authorized', 'on', true);
  v_order := public.sniper_live_order_prepare(
    p_telegram_id, p_client_order_id, p_mint, 'buy', p_amount, 'sol'
  );
  PERFORM pg_catalog.set_config('app.sniper_pre_launch_authorized', 'off', true);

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

NOTIFY pgrst, 'reload schema';
COMMIT;
