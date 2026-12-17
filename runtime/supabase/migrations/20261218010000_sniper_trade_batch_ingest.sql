-- Batch latency must not make every trade share a transaction-start timestamp.
-- Retention remains off the hot path. Preserve the current single-event contract.
-- Do not run table-wide retention deletes on every incoming trade event.
-- Trade ingestion is a hot path; retention runs separately in small batches.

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
  v_event_at := coalesce(
    pg_catalog.to_timestamp(((nullif(p_event->>'eventAt','')::numeric / 1000))::double precision),
    pg_catalog.clock_timestamp()
  );
  INSERT INTO sniper.token_trades (
    mint,signature,trader,side,sol_amount,token_amount,price_sol,
    market_cap_sol,v_sol_in_bonding_curve,v_tokens_in_bonding_curve,event_at,received_at,source
  ) VALUES (
    v_mint,v_signature,v_trader,v_side,v_sol,v_tokens,v_price,
    v_market_cap,v_v_sol,v_v_tokens,v_event_at,pg_catalog.clock_timestamp(),v_source
  )
  ON CONFLICT (signature) DO NOTHING
  RETURNING pg_catalog.jsonb_build_object(
    'mint',mint,'signature',signature,'side',side,'solAmount',sol_amount,
    'tokenAmount',token_amount,'priceSol',price_sol,
    'eventAt',(extract(epoch FROM event_at)*1000)::bigint
  ) INTO v_result;

  IF v_result IS NOT NULL THEN
    PERFORM public.sniper_paper_engine_process(v_mint);
  END IF;

  -- Retention deliberately removed from this per-event function.
  RETURN coalesce(v_result,pg_catalog.jsonb_build_object('duplicate',true,'signature',v_signature));
END;
$function$;


-- Retain all deployed Paper rules, including the later exit-mark liquidity change.
-- Only change the evaluation clock from transaction time to per-event time.
DO $migration$
DECLARE definition text;
BEGIN
  SELECT pg_catalog.pg_get_functiondef('public.sniper_paper_engine_process(text)'::regprocedure)
    INTO definition;
  IF position('v_now timestamptz := pg_catalog.now()' in definition) > 0 THEN
    EXECUTE replace(definition, 'v_now timestamptz := pg_catalog.now()',
                                'v_now timestamptz := pg_catalog.clock_timestamp()');
  ELSIF position('v_now timestamptz := pg_catalog.clock_timestamp()' in definition) = 0 THEN
    RAISE EXCEPTION 'Unexpected Paper evaluation clock; review batch migration';
  END IF;
END
$migration$;

-- No bulk insert: for every item, insert then evaluate Paper before the next item.
-- An identical signature is a no-op, including the Paper evaluation.
-- Max 16 bounds transaction size/lock duration. Empty batch is a capability probe.
CREATE OR REPLACE FUNCTION public.sniper_trade_upsert_batch(p_events jsonb)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_event jsonb;
  v_key text;
  v_result jsonb;
  v_results jsonb := '[]'::jsonb;
BEGIN
  IF p_events IS NULL OR pg_catalog.jsonb_typeof(p_events) <> 'array'
    THEN RAISE EXCEPTION 'invalid_sniper_trade_batch'; END IF;
  IF pg_catalog.jsonb_array_length(p_events) > 16
    THEN RAISE EXCEPTION 'sniper_trade_batch_too_large'; END IF;
  FOR v_event IN
    SELECT e.value FROM pg_catalog.jsonb_array_elements(p_events)
      WITH ORDINALITY AS e(value, ord) ORDER BY e.ord
  LOOP
    -- Reject malformed input casts before invoking Paper; a numeric exception
    -- inside Paper itself must not be mistaken for invalid incoming data.
    BEGIN
      FOREACH v_key IN ARRAY ARRAY['solAmount','tokenAmount','priceSol','marketCapSol',
                                      'vSolInBondingCurve','vTokensInBondingCurve']
      LOOP
        PERFORM nullif(v_event->>v_key,'')::numeric;
      END LOOP;
      PERFORM pg_catalog.to_timestamp(((nullif(v_event->>'eventAt','')::numeric / 1000))::double precision);
    EXCEPTION WHEN data_exception THEN
      v_results := v_results || pg_catalog.jsonb_build_array(
        pg_catalog.jsonb_build_object('error',true,'code',SQLSTATE));
      CONTINUE;
    END;
    BEGIN
      v_result := public.sniper_trade_upsert(v_event);
    EXCEPTION
      WHEN raise_exception THEN
        -- Only known input validation errors are local rejections.
        -- Any unexpected Paper failure aborts the entire batch for replay.
        IF SQLERRM NOT IN ('invalid_sniper_trade_event','invalid_sniper_trade_mint',
          'sniper_trade_signature_required','invalid_sniper_trade_side',
          'invalid_sniper_trade_sol_amount','invalid_sniper_trade_token_amount',
          'invalid_sniper_trade_price','invalid_sniper_trade_source') THEN RAISE; END IF;
        v_result := pg_catalog.jsonb_build_object('error',true,'code',SQLERRM);
    END;
    v_results := v_results || pg_catalog.jsonb_build_array(v_result);
  END LOOP;
  RETURN pg_catalog.jsonb_build_object('results',v_results);
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_trade_upsert_batch(jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_trade_upsert_batch(jsonb) TO service_role;
