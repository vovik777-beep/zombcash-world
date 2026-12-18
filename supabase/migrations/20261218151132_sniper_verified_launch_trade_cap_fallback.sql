-- Restore capitalization for sparse Shrine trade packets on verified 1bn-supply launches.
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '15s';

CREATE OR REPLACE FUNCTION public.sniper_trade_upsert(p_event jsonb)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE
  v_mint text;
  v_signature text;
  v_side text;
  v_sol numeric;
  v_tokens numeric;
  v_price numeric;
  v_market_cap numeric;
  v_v_sol numeric;
  v_v_tokens numeric;
  v_event_at timestamptz;
  v_trader text;
  v_source text;
  v_result jsonb;
BEGIN
  IF p_event IS NULL OR pg_catalog.jsonb_typeof(p_event) <> 'object' THEN
    RAISE EXCEPTION 'invalid_sniper_trade_event';
  END IF;
  v_mint := coalesce(p_event->>'mint','');
  IF pg_catalog.length(v_mint) < 32 OR pg_catalog.length(v_mint) > 44
     OR v_mint !~ '^[1-9A-HJ-NP-Za-km-z]+$' THEN
    RAISE EXCEPTION 'invalid_sniper_trade_mint';
  END IF;
  v_signature := nullif(pg_catalog.left(p_event->>'signature',128),'');
  IF v_signature IS NULL THEN RAISE EXCEPTION 'sniper_trade_signature_required'; END IF;
  v_side := lower(coalesce(p_event->>'side',''));
  IF v_side NOT IN ('buy','sell') THEN RAISE EXCEPTION 'invalid_sniper_trade_side'; END IF;
  v_sol := nullif(p_event->>'solAmount','')::numeric;
  v_tokens := nullif(p_event->>'tokenAmount','')::numeric;
  v_price := nullif(p_event->>'priceSol','')::numeric;
  v_market_cap := nullif(p_event->>'marketCapSol','')::numeric;
  v_v_sol := nullif(p_event->>'vSolInBondingCurve','')::numeric;
  v_v_tokens := nullif(p_event->>'vTokensInBondingCurve','')::numeric;
  IF v_sol IS NOT NULL AND v_sol < 0 THEN RAISE EXCEPTION 'invalid_sniper_trade_sol_amount'; END IF;
  IF v_tokens IS NOT NULL AND v_tokens < 0 THEN RAISE EXCEPTION 'invalid_sniper_trade_token_amount'; END IF;
  IF v_price IS NULL AND v_sol > 0 AND v_tokens > 0 THEN v_price := v_sol / v_tokens; END IF;
  IF v_price IS NULL AND v_v_sol > 0 AND v_v_tokens > 0 THEN v_price := v_v_sol / v_v_tokens; END IF;
  IF v_price IS NOT NULL AND v_price <= 0 THEN RAISE EXCEPTION 'invalid_sniper_trade_price'; END IF;
  IF v_price IS NULL THEN
    RETURN pg_catalog.jsonb_build_object('ignored',true,'reason','missing_sol_curve_price','signature',v_signature);
  END IF;
  v_trader := nullif(pg_catalog.left(p_event->>'trader',64),'');
  v_source := lower(coalesce(p_event->>'source','legacy_unattributed'));
  IF v_source NOT IN ('pumpdev','pumpportal','shrine','helius_standard_ws','legacy_unattributed') THEN
    RAISE EXCEPTION 'invalid_sniper_trade_source';
  END IF;
  -- The direct Shrine PUMPFUN launch normalizer sets source='shrine'
  -- and pool='pump' only when the new_token event verifies a 1bn supply.
  -- Sparse trade packets may omit both marketcap and last price; use the
  -- same SOL/token executed-price formula the existing entry gate uses.
  -- Never assume supply for an unverified launch or overwrite a reported cap.
  IF v_market_cap IS NULL AND v_source='shrine'
     AND v_price>0 AND v_price<'Infinity'::numeric
     AND EXISTS (
       SELECT 1 FROM sniper.launches l
       WHERE l.mint=v_mint AND l.source='shrine' AND l.pool='pump'
     ) THEN
    v_market_cap := v_price*1000000000::numeric;
  END IF;
  v_event_at := coalesce(
    pg_catalog.to_timestamp(((nullif(p_event->>'eventAt','')::numeric / 1000))::double precision),
    pg_catalog.now()
  );
  INSERT INTO sniper.token_trades (
    mint,signature,trader,side,sol_amount,token_amount,price_sol,
    market_cap_sol,v_sol_in_bonding_curve,v_tokens_in_bonding_curve,event_at,received_at,source
  ) VALUES (
    v_mint,v_signature,v_trader,v_side,v_sol,v_tokens,v_price,
    v_market_cap,v_v_sol,v_v_tokens,v_event_at,pg_catalog.now(),v_source
  )
  ON CONFLICT (signature) DO NOTHING
  RETURNING pg_catalog.jsonb_build_object(
    'mint',mint,'signature',signature,'side',side,'solAmount',sol_amount,
    'tokenAmount',token_amount,'priceSol',price_sol,
    'eventAt',(extract(epoch FROM event_at)*1000)::bigint
  ) INTO v_result;

  -- Multiple providers can deliver the same real trade. Only enrich missing
  -- capitalization from Shrine; preserve its original timestamp, trade
  -- amounts, source and identity and do not re-run the Paper engine.
  IF v_result IS NULL AND v_source='shrine'
     AND v_market_cap>0 AND v_market_cap<'Infinity'::numeric THEN
    UPDATE sniper.token_trades t
       SET market_cap_sol=v_market_cap
     WHERE t.signature=v_signature
       AND t.mint=v_mint AND t.side=v_side
       AND t.market_cap_sol IS NULL;
  END IF;

  IF v_result IS NOT NULL AND EXISTS (
    SELECT 1
      FROM sniper.user_settings s
     WHERE s.mode = 'paper'
       AND (s.enabled IS TRUE OR EXISTS (
         SELECT 1
           FROM sniper.paper_positions p
          WHERE p.telegram_id = s.telegram_id
            AND p.mint = v_mint AND p.status = 'open'
       ))
  ) THEN
    PERFORM public.sniper_paper_engine_process(v_mint);
  END IF;

  -- Retention deliberately removed from this per-event function.
  RETURN coalesce(v_result,pg_catalog.jsonb_build_object('duplicate',true,'signature',v_signature));
END;
$function$;
