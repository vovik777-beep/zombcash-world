-- Decouple free-feed CREATE ingestion and bound actionable CREATE freshness.
BEGIN;
SET LOCAL lock_timeout='3s';

CREATE OR REPLACE FUNCTION public.sniper_pre_launch_create_upsert(
    p_mint text,
    p_creation_signature text,
    p_creation_slot bigint,
    p_bonding_curve text DEFAULT NULL,
    p_creator text DEFAULT NULL,
    p_event_source text DEFAULT 'shredstream',
    p_received_at_ms bigint DEFAULT NULL,
    p_attribution jsonb DEFAULT '{}'::jsonb
) RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE v_row sniper.pre_launch_create_events;
BEGIN
  IF p_mint !~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'
     OR coalesce(length(p_creation_signature),0) NOT BETWEEN 1 AND 128
     OR p_creation_slot IS NULL OR p_creation_slot <= 0
     OR coalesce(p_event_source,'') NOT IN ('shredstream','yellowstone','pumpdev','pumpportal','shrine') THEN
    RAISE EXCEPTION 'invalid_pre_launch_create_identity';
  END IF;

  INSERT INTO sniper.pre_launch_create_events(
    mint, creation_signature, creation_slot, bonding_curve, creator,
    event_source, received_at, attribution
  ) VALUES (
    p_mint, p_creation_signature, p_creation_slot,
    nullif(p_bonding_curve,''), nullif(p_creator,''), p_event_source,
    CASE WHEN p_received_at_ms BETWEEN
      (extract(epoch FROM clock_timestamp()-interval '10 minutes')*1000)::bigint
      AND (extract(epoch FROM clock_timestamp()+interval '10 seconds')*1000)::bigint
      THEN to_timestamp(p_received_at_ms::double precision/1000)
      ELSE clock_timestamp() END,
    coalesce(p_attribution,'{}'::jsonb)
  )
  ON CONFLICT (mint, creation_signature) DO UPDATE SET
    bonding_curve = coalesce(sniper.pre_launch_create_events.bonding_curve, EXCLUDED.bonding_curve),
    creator = coalesce(sniper.pre_launch_create_events.creator, EXCLUDED.creator),
    attribution = sniper.pre_launch_create_events.attribution || EXCLUDED.attribution,
    updated_at = clock_timestamp()
  RETURNING * INTO v_row;

  RETURN jsonb_build_object(
    'ok', true, 'id', v_row.id, 'mint', v_row.mint,
    'creation_signature', v_row.creation_signature,
    'status', v_row.status, 'received_at', v_row.received_at
  );
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_pre_launch_create_upsert(text,text,bigint,text,text,text,bigint,jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_pre_launch_create_upsert(text,text,bigint,text,text,text,bigint,jsonb) TO service_role;


CREATE OR REPLACE FUNCTION public.sniper_pre_launch_create_pending(p_limit integer DEFAULT 100)
RETURNS TABLE(mint text, creation_signature text, creation_slot bigint, bonding_curve text)
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $function$
  SELECT e.mint, e.creation_signature, e.creation_slot, e.bonding_curve
  FROM sniper.pre_launch_create_events e
  WHERE e.status='observed'
    AND e.received_at >= clock_timestamp()-interval '25 seconds'
  ORDER BY e.received_at, e.id
  LIMIT greatest(1,least(coalesce(p_limit,100),200));
$function$;

CREATE OR REPLACE FUNCTION public.sniper_pre_launch_ready_targets(p_limit integer DEFAULT 20)
RETURNS TABLE(
  create_id bigint, mint text, creation_signature text, creation_slot bigint,
  bonding_curve text, creator text, attribution jsonb,
  telegram_id bigint, max_trade_sol numeric
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
BEGIN
  RETURN QUERY
  WITH eligible AS (
    SELECT e.id AS create_id, e.mint, e.creation_signature, e.creation_slot,
           e.bonding_curve, e.creator, e.attribution,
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
      AND e.received_at >= clock_timestamp()-interval '25 seconds'
      AND u.max_trade_sol > 0
      AND NOT EXISTS (
        SELECT 1
        FROM sniper.pre_launch_create_claims existing
        WHERE existing.create_id=e.id
          AND existing.telegram_id=u.telegram_id
          AND (
            existing.completed_at IS NOT NULL
            OR existing.claimed_at >= clock_timestamp()-interval '30 seconds'
          )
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
  FROM eligible e
  JOIN claimed c
    ON c.claimed_create_id=e.create_id
   AND c.claimed_telegram_id=e.telegram_id;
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
    AND e.received_at >= clock_timestamp() - interval '25 seconds'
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

-- One atomic DB write for a CREATE already verified by the separate worker.
-- Only the trusted service role can assert chain readiness. Live prepare still
-- verifies the global switch, eligible CREATE and canonical Live risk gates.
CREATE OR REPLACE FUNCTION public.sniper_pre_launch_create_record_ready(
    p_mint text, p_creation_signature text, p_creation_slot bigint,
    p_bonding_curve text, p_creator text, p_event_source text,
    p_received_at_ms bigint, p_attribution jsonb
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $function$
DECLARE
  v_result jsonb;
  v_row sniper.pre_launch_create_events%rowtype;
  v_enabled boolean;
BEGIN
  SELECT (s.discovery_sources #> '{pre_launch_entry,enabled}') = 'true'::jsonb
  INTO v_enabled FROM public.sniper_smart_money_source_settings s WHERE s.singleton IS TRUE;
  IF v_enabled IS DISTINCT FROM TRUE THEN
    RETURN jsonb_build_object('ok',false,'error','pre_launch_entry_disabled');
  END IF;
  IF p_received_at_ms IS NULL
     OR p_received_at_ms NOT BETWEEN
         (extract(epoch FROM clock_timestamp()-interval '25 seconds')*1000)::bigint
         AND (extract(epoch FROM clock_timestamp()+interval '5 seconds')*1000)::bigint
     OR p_bonding_curve IS NULL OR p_bonding_curve !~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$' THEN
    RETURN jsonb_build_object('ok',false,'error','pre_launch_create_stale_or_invalid');
  END IF;
  v_result := public.sniper_pre_launch_create_upsert(
    p_mint,p_creation_signature,p_creation_slot,p_bonding_curve,p_creator,
    p_event_source,p_received_at_ms,p_attribution);
  SELECT * INTO v_row FROM sniper.pre_launch_create_events e
  WHERE e.mint=p_mint AND e.creation_signature=p_creation_signature FOR UPDATE;
  IF NOT FOUND OR v_row.creation_slot IS DISTINCT FROM p_creation_slot
     OR v_row.bonding_curve IS DISTINCT FROM p_bonding_curve
     OR v_row.received_at < clock_timestamp()-interval '25 seconds' THEN
    RAISE EXCEPTION 'pre_launch_create_identity_or_freshness_mismatch';
  END IF;
  IF v_row.status IN ('curve_ready','queued','consumed','rejected') THEN
    RETURN jsonb_build_object('ok',true,'status',v_row.status,'id',v_row.id);
  END IF;
  RETURN public.sniper_pre_launch_create_confirm(
    p_mint,p_creation_signature,p_creation_slot,'curve_ready',p_creation_slot,NULL);
END;
$function$;
REVOKE ALL ON FUNCTION public.sniper_pre_launch_create_record_ready(text,text,bigint,text,text,text,bigint,jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_pre_launch_create_record_ready(text,text,bigint,text,text,text,bigint,jsonb) TO service_role;

NOTIFY pgrst, 'reload schema';
COMMIT;
