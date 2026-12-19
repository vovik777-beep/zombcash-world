CREATE OR REPLACE FUNCTION public.sniper_launch_upsert(p_event jsonb)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $function$
DECLARE
  v_mint text; v_signature text; v_name text; v_symbol text; v_creator text; v_uri text;
  v_status text; v_initial_buy numeric; v_market_cap numeric; v_v_sol numeric; v_v_tokens numeric;
  v_pool text; v_event_at timestamptz; v_result jsonb; v_is_mayhem boolean;
BEGIN
  IF p_event IS NULL OR pg_catalog.jsonb_typeof(p_event) <> 'object' THEN RAISE EXCEPTION 'invalid_sniper_launch_event'; END IF;
  v_mint := coalesce(p_event->>'mint','');
  IF pg_catalog.length(v_mint) < 32 OR pg_catalog.length(v_mint) > 44 OR v_mint !~ '^[1-9A-HJ-NP-Za-km-z]+$' THEN RAISE EXCEPTION 'invalid_sniper_launch_mint'; END IF;
  v_signature := nullif(pg_catalog.left(p_event->>'signature',128),'');
  v_name := coalesce(pg_catalog.left(p_event->>'name',96),'');
  v_symbol := coalesce(nullif(pg_catalog.left(p_event->>'symbol',24),''),'TOKEN');
  v_creator := nullif(pg_catalog.left(p_event->>'creator',64),'');
  v_uri := nullif(pg_catalog.left(p_event->>'uri',512),'');
  v_pool := nullif(pg_catalog.left(p_event->>'pool',64),'');
  v_status := CASE WHEN lower(coalesce(p_event->>'eventType',p_event->>'txType','create')) IN ('complete','migration','migrate') THEN 'migrated' ELSE 'detected' END;
  v_initial_buy := nullif(p_event->>'initialBuy','')::numeric;
  v_market_cap := nullif(p_event->>'marketCapSol','')::numeric;
  v_v_sol := nullif(p_event->>'vSolInBondingCurve','')::numeric;
  v_v_tokens := nullif(p_event->>'vTokensInBondingCurve','')::numeric;
  v_is_mayhem := coalesce((p_event->>'isMayhem')::boolean,false);
  v_event_at := coalesce(pg_catalog.to_timestamp(((nullif(p_event->>'eventAt','')::numeric / 1000))::double precision),pg_catalog.now());
  INSERT INTO sniper.launches (mint,signature,token_name,token_symbol,creator,metadata_uri,source,status,initial_buy,market_cap_sol,v_sol_in_bonding_curve,v_tokens_in_bonding_curve,pool,event_at,received_at,updated_at,is_mayhem)
  VALUES (v_mint,v_signature,v_name,v_symbol,v_creator,v_uri,coalesce(nullif(p_event->>'source',''),'pumpportal'),v_status,v_initial_buy,v_market_cap,v_v_sol,v_v_tokens,v_pool,v_event_at,pg_catalog.now(),pg_catalog.now(),v_is_mayhem)
  ON CONFLICT (mint) DO UPDATE SET
    signature=coalesce(excluded.signature,sniper.launches.signature),
    token_name=coalesce(nullif(excluded.token_name,''),sniper.launches.token_name),
    token_symbol=coalesce(nullif(excluded.token_symbol,'TOKEN'),sniper.launches.token_symbol),
    creator=coalesce(excluded.creator,sniper.launches.creator),
    metadata_uri=coalesce(excluded.metadata_uri,sniper.launches.metadata_uri),
    status=CASE WHEN excluded.status='migrated' THEN 'migrated' ELSE sniper.launches.status END,
    initial_buy=coalesce(excluded.initial_buy,sniper.launches.initial_buy),
    market_cap_sol=coalesce(excluded.market_cap_sol,sniper.launches.market_cap_sol),
    v_sol_in_bonding_curve=coalesce(excluded.v_sol_in_bonding_curve,sniper.launches.v_sol_in_bonding_curve),
    v_tokens_in_bonding_curve=coalesce(excluded.v_tokens_in_bonding_curve,sniper.launches.v_tokens_in_bonding_curve),
    pool=coalesce(excluded.pool,sniper.launches.pool),
    is_mayhem=sniper.launches.is_mayhem OR excluded.is_mayhem,
    event_at=least(sniper.launches.event_at,excluded.event_at),
    updated_at=pg_catalog.now()
  RETURNING pg_catalog.jsonb_build_object('mint',mint,'name',token_name,'symbol',token_symbol,'creator',creator,'uri',metadata_uri,'source',source,'status',status,'pool',pool,'isMayhem',is_mayhem) INTO v_result;
  -- Retention is handled by the bounded maintenance RPC, not on every ingest.
  RETURN v_result;
END;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_launch_prune(p_batch_size integer DEFAULT 100)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $function$
DECLARE
  v_batch_size integer := greatest(1, least(coalesce(p_batch_size, 100), 500));
  v_stale_deleted integer := 0;
  v_overflow_deleted integer := 0;
BEGIN
  WITH victims AS (
    SELECT mint FROM sniper.launches
    WHERE received_at < pg_catalog.now() - interval '48 hours'
    ORDER BY received_at ASC LIMIT v_batch_size
  )
  DELETE FROM sniper.launches l USING victims v WHERE l.mint = v.mint;
  GET DIAGNOSTICS v_stale_deleted = ROW_COUNT;

  IF v_stale_deleted < v_batch_size THEN
    WITH victims AS (
      SELECT mint FROM sniper.launches
      ORDER BY received_at DESC OFFSET 1000
      LIMIT (v_batch_size - v_stale_deleted)
    )
    DELETE FROM sniper.launches l USING victims v WHERE l.mint = v.mint;
    GET DIAGNOSTICS v_overflow_deleted = ROW_COUNT;
  END IF;

  RETURN pg_catalog.jsonb_build_object('ok', true, 'stale_deleted', v_stale_deleted,
    'overflow_deleted', v_overflow_deleted, 'batch_size', v_batch_size);
END;
$function$;