-- Preserve PumpPortal as a distinct CREATE source in the durable Pre-Launch inbox.
-- No order preparation, BUY/SELL logic, settings, or capacity limits are changed.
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

COMMIT;
