-- Reject delayed Pre-Launch CREATEs at ingestion and confirmation.
-- Do not turn an old producer timestamp into a fresh server timestamp.
BEGIN;
SET LOCAL lock_timeout='3s';

CREATE OR REPLACE FUNCTION public.sniper_pre_launch_create_upsert(
  p_mint text,
  p_creation_signature text,
  p_creation_slot bigint,
  p_bonding_curve text DEFAULT NULL::text,
  p_creator text DEFAULT NULL::text,
  p_event_source text DEFAULT 'shredstream'::text,
  p_received_at_ms bigint DEFAULT NULL::bigint,
  p_attribution jsonb DEFAULT '{}'::jsonb
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_row sniper.pre_launch_create_events;
  v_now timestamptz := clock_timestamp();
BEGIN
  IF p_mint !~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'
     OR coalesce(length(p_creation_signature),0) NOT BETWEEN 1 AND 128
     OR p_creation_slot IS NULL OR p_creation_slot <= 0
     OR coalesce(p_event_source,'') NOT IN ('shredstream','yellowstone','pumpdev','pumpportal','shrine') THEN
    RAISE EXCEPTION 'invalid_pre_launch_create_identity';
  END IF;

  IF p_received_at_ms IS NOT NULL
     AND p_received_at_ms < (extract(epoch FROM v_now - interval '15 seconds') * 1000)::bigint THEN
    RETURN jsonb_build_object('ok',false,'status','rejected','reason','stale_over_15s');
  END IF;
  IF p_received_at_ms IS NOT NULL
     AND p_received_at_ms > (extract(epoch FROM v_now + interval '10 seconds') * 1000)::bigint THEN
    RETURN jsonb_build_object('ok',false,'status','rejected','reason','invalid_received_at');
  END IF;

  INSERT INTO sniper.pre_launch_create_events(
    mint, creation_signature, creation_slot, bonding_curve, creator,
    event_source, received_at, attribution
  ) VALUES (
    p_mint, p_creation_signature, p_creation_slot,
    nullif(p_bonding_curve,''), nullif(p_creator,''), p_event_source,
    CASE WHEN p_received_at_ms IS NULL THEN v_now
         ELSE to_timestamp(p_received_at_ms::double precision/1000) END,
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

CREATE OR REPLACE FUNCTION public.sniper_pre_launch_create_confirm(
  p_mint text,
  p_creation_signature text,
  p_creation_slot bigint,
  p_status text,
  p_confirmation_slot bigint DEFAULT NULL::bigint,
  p_error text DEFAULT NULL::text
)
RETURNS jsonb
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
        WHEN e.received_at >= clock_timestamp() - interval '15 seconds' THEN p_status
        ELSE 'rejected'
      END,
      confirmed_at = CASE
        WHEN e.received_at >= clock_timestamp() - interval '15 seconds'
             AND p_status IN ('confirmed','curve_ready') THEN clock_timestamp()
        ELSE NULL
      END,
      confirmation_slot = CASE
        WHEN e.received_at >= clock_timestamp() - interval '15 seconds' THEN p_confirmation_slot
        ELSE NULL
      END,
      confirmation_error = CASE
        WHEN e.received_at < clock_timestamp() - interval '15 seconds' THEN 'stale_over_15s'
        ELSE left(coalesce(p_error,''),160)
      END,
      updated_at = clock_timestamp()
  WHERE e.mint=p_mint AND e.creation_signature=p_creation_signature
    AND e.creation_slot=p_creation_slot AND e.status='observed'
  RETURNING e.status INTO v_status;

  RETURN jsonb_build_object('ok',v_status IS NOT NULL,'status',v_status);
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_pre_launch_create_upsert(text,text,bigint,text,text,text,bigint,jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_pre_launch_create_upsert(text,text,bigint,text,text,text,bigint,jsonb) TO service_role;
REVOKE ALL ON FUNCTION public.sniper_pre_launch_create_confirm(text,text,bigint,text,bigint,text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_pre_launch_create_confirm(text,text,bigint,text,bigint,text) TO service_role;

NOTIFY pgrst, 'reload schema';
COMMIT;
