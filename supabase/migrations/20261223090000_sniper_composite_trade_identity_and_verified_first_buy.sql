-- Issue #403: canonical market-event identity and fail-closed first-buy ordering.
-- This migration is additive to the first-buy-only deployment. It does not change
-- order execution, position ledgers, strategy thresholds, or financial settings.
BEGIN;
SET LOCAL lock_timeout='3s';
SET LOCAL statement_timeout='30s';

-- A transaction may contain multiple Pump.fun trade events, including multiple
-- mints. Keep the original Solana signature and distinguish the event itself.
ALTER TABLE sniper.token_trades
  ADD COLUMN IF NOT EXISTS event_index integer NOT NULL DEFAULT 0,
  ADD COLUMN IF NOT EXISTS event_slot bigint,
  ADD COLUMN IF NOT EXISTS transaction_index integer;

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
    WHERE conrelid='sniper.token_trades'::regclass
      AND conname='token_trades_event_index_nonnegative'
  ) THEN
    ALTER TABLE sniper.token_trades
      ADD CONSTRAINT token_trades_event_index_nonnegative CHECK (event_index >= 0);
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
    WHERE conrelid='sniper.token_trades'::regclass
      AND conname='token_trades_transaction_index_nonnegative'
  ) THEN
    ALTER TABLE sniper.token_trades
      ADD CONSTRAINT token_trades_transaction_index_nonnegative
      CHECK (transaction_index IS NULL OR transaction_index >= 0);
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
    WHERE conrelid='sniper.token_trades'::regclass
      AND conname='token_trades_event_slot_nonnegative'
  ) THEN
    ALTER TABLE sniper.token_trades
      ADD CONSTRAINT token_trades_event_slot_nonnegative
      CHECK (event_slot IS NULL OR event_slot >= 0);
  END IF;
END $$;

-- Existing rows are already unique by signature, so the composite key is
-- collision-free when introduced. New events use (signature,mint,event_index).
ALTER TABLE sniper.token_trades
  DROP CONSTRAINT IF EXISTS token_trades_signature_key;
CREATE UNIQUE INDEX IF NOT EXISTS token_trades_event_identity_key
  ON sniper.token_trades(signature,mint,event_index);

-- A mint can have a first independent BUY for many different wallets.
-- Replace the legacy one-row-per-mint key with one row per (mint,trader).
ALTER TABLE sniper.first_launch_buys
  DROP CONSTRAINT IF EXISTS first_launch_buys_pkey;
CREATE UNIQUE INDEX IF NOT EXISTS first_launch_buys_mint_trader_key
  ON sniper.first_launch_buys(mint,trader);

ALTER TABLE sniper.first_launch_buys
  ADD COLUMN IF NOT EXISTS event_index integer NOT NULL DEFAULT 0,
  ADD COLUMN IF NOT EXISTS event_slot bigint,
  ADD COLUMN IF NOT EXISTS transaction_index integer,
  ADD COLUMN IF NOT EXISTS launch_slot bigint,
  ADD COLUMN IF NOT EXISTS launch_transaction_index integer,
  ADD COLUMN IF NOT EXISTS launch_event_index integer NOT NULL DEFAULT 0,
  ADD COLUMN IF NOT EXISTS order_verified boolean NOT NULL DEFAULT false,
  ADD COLUMN IF NOT EXISTS coverage_complete boolean NOT NULL DEFAULT false;

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
    WHERE conrelid='sniper.first_launch_buys'::regclass
      AND conname='first_launch_buys_event_index_nonnegative'
  ) THEN
    ALTER TABLE sniper.first_launch_buys
      ADD CONSTRAINT first_launch_buys_event_index_nonnegative CHECK (event_index >= 0);
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
    WHERE conrelid='sniper.first_launch_buys'::regclass
      AND conname='first_launch_buys_slot_indexes_nonnegative'
  ) THEN
    ALTER TABLE sniper.first_launch_buys
      ADD CONSTRAINT first_launch_buys_slot_indexes_nonnegative CHECK (
        (event_slot IS NULL OR event_slot >= 0)
        AND (transaction_index IS NULL OR transaction_index >= 0)
        AND (launch_slot IS NULL OR launch_slot >= 0)
        AND (launch_transaction_index IS NULL OR launch_transaction_index >= 0)
      );
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
    WHERE conrelid='sniper.first_launch_buys'::regclass
      AND conname='first_launch_buys_order_metadata_consistent'
  ) THEN
    ALTER TABLE sniper.first_launch_buys
      ADD CONSTRAINT first_launch_buys_order_metadata_consistent CHECK (
        NOT order_verified OR (
          event_slot IS NOT NULL AND transaction_index IS NOT NULL
          AND launch_slot IS NOT NULL AND launch_transaction_index IS NOT NULL
          AND (launch_slot,launch_transaction_index,launch_event_index)
              < (event_slot,transaction_index,event_index)
        )
      );
  END IF;
END $$;

CREATE INDEX IF NOT EXISTS first_launch_buys_verified_event_idx
  ON sniper.first_launch_buys(mint,trader,event_slot,transaction_index,event_index)
  WHERE order_verified IS TRUE AND coverage_complete IS TRUE;

CREATE OR REPLACE FUNCTION public.sniper_trade_upsert(p_event jsonb)
RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $function$
DECLARE
  v_mint text;
  v_signature text;
  v_event_index integer;
  v_event_slot bigint;
  v_transaction_index integer;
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
  v_event_index := coalesce(nullif(p_event->>'eventIndex','')::integer,0);
  IF v_event_index < 0 THEN RAISE EXCEPTION 'invalid_sniper_trade_event_index'; END IF;
  v_event_slot := nullif(p_event->>'slot','')::bigint;
  v_transaction_index := nullif(p_event->>'transactionIndex','')::integer;
  IF v_event_slot IS NOT NULL AND v_event_slot < 0 THEN RAISE EXCEPTION 'invalid_sniper_trade_slot'; END IF;
  IF v_transaction_index IS NOT NULL AND v_transaction_index < 0 THEN RAISE EXCEPTION 'invalid_sniper_trade_transaction_index'; END IF;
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
    mint,signature,event_index,event_slot,transaction_index,trader,side,sol_amount,token_amount,price_sol,
    market_cap_sol,v_sol_in_bonding_curve,v_tokens_in_bonding_curve,event_at,received_at,source
  ) VALUES (
    v_mint,v_signature,v_event_index,v_event_slot,v_transaction_index,v_trader,v_side,v_sol,v_tokens,v_price,
    v_market_cap,v_v_sol,v_v_tokens,v_event_at,pg_catalog.now(),v_source
  )
  ON CONFLICT (signature,mint,event_index) DO NOTHING
  RETURNING pg_catalog.jsonb_build_object(
    'mint',mint,'signature',signature,'eventIndex',event_index,'side',side,'solAmount',sol_amount,
    'tokenAmount',token_amount,'priceSol',price_sol,'eventAt',(extract(epoch FROM event_at)*1000)::bigint
  ) INTO v_result;

  -- A second provider may enrich a missing market cap for the exact same event.
  -- It cannot overwrite event identity, timestamp, amounts, or source.
  IF v_result IS NULL AND v_source='shrine'
     AND v_market_cap>0 AND v_market_cap<'Infinity'::numeric THEN
    UPDATE sniper.token_trades t
       SET market_cap_sol=v_market_cap
     WHERE t.signature=v_signature AND t.mint=v_mint
       AND t.event_index=v_event_index AND t.side=v_side
       AND t.market_cap_sol IS NULL;
  END IF;

  IF v_result IS NOT NULL AND EXISTS (
    SELECT 1 FROM sniper.user_settings s
    WHERE s.mode='paper'
      AND (s.enabled IS TRUE OR EXISTS (
        SELECT 1 FROM sniper.paper_positions p
        WHERE p.telegram_id=s.telegram_id AND p.mint=v_mint AND p.status='open'
      ))
  ) THEN
    PERFORM public.sniper_paper_engine_process(v_mint);
  END IF;

  RETURN coalesce(v_result,pg_catalog.jsonb_build_object(
    'duplicate',true,'signature',v_signature,'mint',v_mint,'eventIndex',v_event_index
  ));
END;
$function$;
REVOKE ALL ON FUNCTION public.sniper_trade_upsert(jsonb) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_trade_upsert(jsonb) TO service_role;

CREATE OR REPLACE FUNCTION public.sniper_first_launch_buy_capture_batch(p_rows jsonb)
RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $function$
DECLARE
  item jsonb; l jsonb; t jsonb; stamp timestamptz; start_stamp timestamptz;
  v_count integer:=0; n integer; v_config jsonb;
  v_event_index integer; v_event_slot bigint; v_transaction_index integer;
  v_launch_slot bigint; v_launch_transaction_index integer; v_launch_event_index integer;
  v_order_verified boolean; v_coverage_complete boolean;
BEGIN
  IF NOT sniper.first_buy_only_active() THEN
    RETURN jsonb_build_object('ok',false,'inserted',0);
  END IF;
  IF jsonb_typeof(p_rows) IS DISTINCT FROM 'array' THEN RAISE EXCEPTION 'invalid_first_buy_batch'; END IF;
  IF jsonb_array_length(p_rows) NOT BETWEEN 1 AND 16 THEN RAISE EXCEPTION 'invalid_first_buy_batch_size'; END IF;
  SELECT discovery_sources INTO v_config FROM public.sniper_smart_money_source_settings WHERE singleton;
  IF coalesce(v_config #>> '{new_launches,enabled}','true')='false' THEN
    RETURN jsonb_build_object('ok',true,'inserted',0);
  END IF;
  FOR item IN SELECT value FROM jsonb_array_elements(p_rows)
  LOOP
    l:=item->'launch'; t:=item->'trade';
    IF coalesce(l->>'source','') NOT IN ('pumpdev','pumpportal','shrine')
       OR coalesce(l->>'eventType','') NOT IN ('create','new_token')
       OR coalesce(l->>'mint','') !~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'
       OR coalesce(l->>'creator','') !~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'
       OR (t->>'mint') IS DISTINCT FROM (l->>'mint')
       OR (t->>'side') IS DISTINCT FROM 'buy'
       OR coalesce(t->>'trader','') !~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'
       OR t->>'trader'=l->>'creator'
       OR coalesce(length(t->>'signature'),0) NOT BETWEEN 1 AND 128
       OR (l->>'source'='pumpdev' AND coalesce(v_config #>> '{new_launches,sources,pumpdev}','true')='false')
       OR (l->>'source'='pumpportal' AND coalesce(v_config #>> '{new_launches,sources,pumpportal_launches}','true')='false')
       OR NOT coalesce(pg_input_is_valid(l->>'eventAt','bigint'),false)
       OR NOT coalesce(pg_input_is_valid(t->>'eventAt','bigint'),false)
       OR jsonb_typeof(t->'solAmount') IS DISTINCT FROM 'number'
       OR jsonb_typeof(t->'tokenAmount') IS DISTINCT FROM 'number'
       OR jsonb_typeof(t->'priceSol') IS DISTINCT FROM 'number'
    THEN CONTINUE; END IF;
    IF (t->>'solAmount')::numeric<=0 OR (t->>'tokenAmount')::numeric<=0 OR (t->>'priceSol')::numeric<=0
       OR (l->>'eventAt')::bigint NOT BETWEEN 1000000000000 AND 9999999999999
       OR (t->>'eventAt')::bigint NOT BETWEEN 1000000000000 AND 9999999999999
    THEN CONTINUE; END IF;
    v_event_index:=coalesce(nullif(t->>'eventIndex','')::integer,0);
    v_event_slot:=nullif(t->>'slot','')::bigint;
    v_transaction_index:=nullif(t->>'transactionIndex','')::integer;
    v_launch_slot:=nullif(l->>'slot','')::bigint;
    v_launch_transaction_index:=nullif(l->>'transactionIndex','')::integer;
    v_launch_event_index:=coalesce(nullif(l->>'eventIndex','')::integer,0);
    v_order_verified:=coalesce((t->>'orderVerified')::boolean,false)
      AND coalesce((l->>'orderVerified')::boolean,false)
      AND v_event_slot IS NOT NULL AND v_transaction_index IS NOT NULL
      AND v_launch_slot IS NOT NULL AND v_launch_transaction_index IS NOT NULL
      AND (v_launch_slot,v_launch_transaction_index,v_launch_event_index)
          < (v_event_slot,v_transaction_index,v_event_index);
    v_coverage_complete:=v_order_verified
      AND coalesce((l->>'coverageComplete')::boolean,false)
      AND coalesce((t->>'coverageComplete')::boolean,false);
    IF v_event_index<0 OR v_launch_event_index<0
       OR (v_event_slot IS NOT NULL AND v_event_slot<0)
       OR (v_transaction_index IS NOT NULL AND v_transaction_index<0)
       OR (v_launch_slot IS NOT NULL AND v_launch_slot<0)
       OR (v_launch_transaction_index IS NOT NULL AND v_launch_transaction_index<0)
    THEN CONTINUE; END IF;
    stamp:=to_timestamp((t->>'eventAt')::double precision/1000);
    start_stamp:=to_timestamp((l->>'eventAt')::double precision/1000);
    IF stamp NOT BETWEEN clock_timestamp()-interval '25 seconds' AND clock_timestamp()+interval '2 seconds'
       OR stamp NOT BETWEEN start_stamp AND start_stamp+interval '60 seconds'
    THEN CONTINUE; END IF;

    INSERT INTO sniper.first_launch_buys(
      mint,signature,creator,trader,launch_source,launch_at,event_at,sol_amount,price_sol,market_cap_sol,
      event_index,event_slot,transaction_index,launch_slot,launch_transaction_index,launch_event_index,
      order_verified,coverage_complete
    ) VALUES (
      l->>'mint',t->>'signature',l->>'creator',t->>'trader',l->>'source',start_stamp,stamp,
      (t->>'solAmount')::numeric,(t->>'priceSol')::numeric,
      CASE WHEN jsonb_typeof(t->'marketCapSol')='number' THEN (t->>'marketCapSol')::numeric END,
      v_event_index,v_event_slot,v_transaction_index,v_launch_slot,v_launch_transaction_index,
      v_launch_event_index,v_order_verified,v_coverage_complete
    )
    ON CONFLICT(mint,trader) DO UPDATE SET
      signature=EXCLUDED.signature,
      trader=EXCLUDED.trader,
      event_at=EXCLUDED.event_at,
      sol_amount=EXCLUDED.sol_amount,
      price_sol=EXCLUDED.price_sol,
      market_cap_sol=EXCLUDED.market_cap_sol,
      event_index=EXCLUDED.event_index,
      event_slot=EXCLUDED.event_slot,
      transaction_index=EXCLUDED.transaction_index,
      aggregator_at=CASE
        WHEN sniper.first_launch_buys.signature=EXCLUDED.signature
         AND sniper.first_launch_buys.event_index=EXCLUDED.event_index
        THEN sniper.first_launch_buys.aggregator_at ELSE NULL END,
      liquidity_usd=CASE
        WHEN sniper.first_launch_buys.signature=EXCLUDED.signature
         AND sniper.first_launch_buys.event_index=EXCLUDED.event_index
        THEN sniper.first_launch_buys.liquidity_usd ELSE NULL END,
      market_cap_usd=CASE
        WHEN sniper.first_launch_buys.signature=EXCLUDED.signature
         AND sniper.first_launch_buys.event_index=EXCLUDED.event_index
        THEN sniper.first_launch_buys.market_cap_usd ELSE NULL END,
      volume_m5_usd=CASE
        WHEN sniper.first_launch_buys.signature=EXCLUDED.signature
         AND sniper.first_launch_buys.event_index=EXCLUDED.event_index
        THEN sniper.first_launch_buys.volume_m5_usd ELSE NULL END,
      buys_m5=CASE
        WHEN sniper.first_launch_buys.signature=EXCLUDED.signature
         AND sniper.first_launch_buys.event_index=EXCLUDED.event_index
        THEN sniper.first_launch_buys.buys_m5 ELSE NULL END,
      sells_m5=CASE
        WHEN sniper.first_launch_buys.signature=EXCLUDED.signature
         AND sniper.first_launch_buys.event_index=EXCLUDED.event_index
        THEN sniper.first_launch_buys.sells_m5 ELSE NULL END,
      launch_slot=EXCLUDED.launch_slot,
      launch_transaction_index=EXCLUDED.launch_transaction_index,
      launch_event_index=EXCLUDED.launch_event_index,
      order_verified=EXCLUDED.order_verified,
      coverage_complete=EXCLUDED.coverage_complete
    WHERE (
      sniper.first_launch_buys.signature=EXCLUDED.signature
      AND sniper.first_launch_buys.event_index=EXCLUDED.event_index
      AND (
        (NOT sniper.first_launch_buys.order_verified AND EXCLUDED.order_verified)
        OR (sniper.first_launch_buys.order_verified AND NOT sniper.first_launch_buys.coverage_complete
            AND EXCLUDED.coverage_complete)
      )
    ) OR (
      sniper.first_launch_buys.order_verified IS TRUE
      AND EXCLUDED.order_verified IS TRUE
      AND (EXCLUDED.event_slot,EXCLUDED.transaction_index,EXCLUDED.event_index)
          < (sniper.first_launch_buys.event_slot,sniper.first_launch_buys.transaction_index,
             sniper.first_launch_buys.event_index)
    );
    GET DIAGNOSTICS n=ROW_COUNT;
    IF n=1 THEN
      PERFORM public.sniper_launch_upsert(l);
      PERFORM public.sniper_trade_upsert(t);
      v_count:=v_count+1;
    END IF;
  END LOOP;
  DELETE FROM sniper.first_launch_buys f USING (
    SELECT mint,trader FROM sniper.first_launch_buys
    WHERE received_at<clock_timestamp()-interval '3 hours'
    ORDER BY received_at LIMIT 128
  ) expired WHERE expired.mint=f.mint AND expired.trader=f.trader;
  RETURN jsonb_build_object('ok',true,'inserted',v_count);
END;
$function$;
REVOKE ALL ON FUNCTION public.sniper_first_launch_buy_capture_batch(jsonb) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_first_launch_buy_capture_batch(jsonb) TO service_role;

CREATE OR REPLACE FUNCTION public.sniper_first_launch_buy_snapshot_batch(p_rows jsonb)
RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $function$
DECLARE
  item jsonb; n integer; written integer:=0; v_event_index integer;
BEGIN
  IF NOT sniper.first_buy_only_active() THEN RETURN 0; END IF;
  IF jsonb_typeof(p_rows) IS DISTINCT FROM 'array' THEN RAISE EXCEPTION 'invalid_first_buy_snapshot'; END IF;
  IF jsonb_array_length(p_rows) NOT BETWEEN 1 AND 16 THEN RAISE EXCEPTION 'invalid_first_buy_snapshot_size'; END IF;
  FOR item IN SELECT value FROM jsonb_array_elements(p_rows)
  LOOP
    IF jsonb_typeof(item->'liquidity_usd') IS DISTINCT FROM 'number'
       OR jsonb_typeof(item->'market_cap_usd') IS DISTINCT FROM 'number'
       OR jsonb_typeof(item->'volume_m5_usd') IS DISTINCT FROM 'number'
       OR NOT coalesce(pg_input_is_valid(item->>'buys_m5','integer'),false)
       OR NOT coalesce(pg_input_is_valid(item->>'sells_m5','integer'),false)
       OR NOT coalesce(pg_input_is_valid(coalesce(item->>'event_index','0'),'integer'),false)
    THEN CONTINUE; END IF;
    v_event_index:=coalesce(nullif(item->>'event_index','')::integer,0);
    IF v_event_index<0
       OR (item->>'liquidity_usd')::numeric<=0 OR (item->>'market_cap_usd')::numeric<=0
       OR (item->>'volume_m5_usd')::numeric<=0 OR (item->>'buys_m5')::integer<1
       OR (item->>'sells_m5')::integer<0
    THEN CONTINUE; END IF;
    UPDATE sniper.first_launch_buys f SET
      aggregator_at=clock_timestamp(),
      liquidity_usd=(item->>'liquidity_usd')::numeric,
      market_cap_usd=(item->>'market_cap_usd')::numeric,
      volume_m5_usd=(item->>'volume_m5_usd')::numeric,
      buys_m5=(item->>'buys_m5')::integer,
      sells_m5=(item->>'sells_m5')::integer
    WHERE f.mint=item->>'mint'
      AND f.signature=item->>'signature'
      AND f.event_index=v_event_index
      AND f.event_at>=clock_timestamp()-interval '25 seconds'
      AND f.aggregator_at IS NULL;
    GET DIAGNOSTICS n=ROW_COUNT;
    written:=written+n;
  END LOOP;
  RETURN written;
END;
$function$;
REVOKE ALL ON FUNCTION public.sniper_first_launch_buy_snapshot_batch(jsonb) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_first_launch_buy_snapshot_batch(jsonb) TO service_role;

CREATE OR REPLACE FUNCTION sniper.first_launch_buy_candidates()
RETURNS TABLE(telegram_id bigint,mint text,launch_at timestamptz,entry_at timestamptz,
  entry_price_sol numeric,entry_trader text,max_trade_sol numeric,max_slippage_bps integer)
LANGUAGE sql SECURITY DEFINER SET search_path TO '' AS $function$
  SELECT s.telegram_id,f.mint,f.launch_at,f.event_at,f.price_sol,f.trader,s.max_trade_sol,s.max_slippage_bps
  FROM sniper.first_launch_buys f
  JOIN sniper.launches l ON l.mint=f.mint AND l.creator=f.creator
  JOIN sniper.user_settings s ON s.enabled AND s.mode='live' AND s.live_armed AND s.live_confirmed_at IS NOT NULL
  JOIN sniper.sol_usd_price fx ON fx.singleton_id=1 AND fx.updated_at>=now()-interval '60 seconds' AND fx.price_usd>0
  WHERE sniper.first_buy_only_active()
    AND f.order_verified IS TRUE AND f.coverage_complete IS TRUE
    AND f.event_slot IS NOT NULL AND f.transaction_index IS NOT NULL
    AND f.launch_slot IS NOT NULL AND f.launch_transaction_index IS NOT NULL
    AND (f.launch_slot,f.launch_transaction_index,f.launch_event_index)
        < (f.event_slot,f.transaction_index,f.event_index)
    AND coalesce((SELECT discovery_sources #>> '{new_launches,enabled}' FROM public.sniper_smart_money_source_settings WHERE singleton),'true')='true'
    AND l.pool='pump'
    AND f.received_at>=now()-interval '25 seconds'
    AND f.event_at BETWEEN now()-interval '15 seconds' AND now()
    AND f.aggregator_at BETWEEN f.received_at AND now()
    AND f.aggregator_at>=now()-interval '10 seconds'
    AND f.sol_amount>=0.2 AND f.liquidity_usd>0 AND f.volume_m5_usd>0
    AND f.buys_m5>=greatest(1,coalesce(s.min_buy_count,1)) AND f.buys_m5>f.sells_m5
    AND f.market_cap_usd BETWEEN 1 AND 1800
    AND (CASE WHEN f.market_cap_sol>0 THEN f.market_cap_sol ELSE f.price_sol*1000000000 END)*fx.price_usd BETWEEN 1 AND 1800
    AND (NOT s.exclude_mayhem OR l.is_mayhem IS NOT TRUE)
    AND (NOT s.require_socials OR EXISTS (SELECT 1 FROM sniper.token_social_status ss WHERE ss.mint=f.mint AND ss.has_socials IS TRUE))
    AND EXISTS (SELECT 1 FROM sniper.wallets w WHERE w.telegram_id=s.telegram_id AND w.status='active'
      AND w.custody_mode='managed' AND w.vault_secret_id IS NOT NULL)
    AND NOT EXISTS (SELECT 1 FROM sniper.positions p WHERE p.telegram_id=s.telegram_id AND p.mint=f.mint)
    AND NOT EXISTS (SELECT 1 FROM sniper.live_orders o WHERE o.telegram_id=s.telegram_id AND o.mint=f.mint AND o.side='buy')
    AND (SELECT count(*) FROM sniper.positions p WHERE p.telegram_id=s.telegram_id
      AND p.status IN ('buy_pending','open','sell_pending'))
      +(SELECT count(*) FROM sniper.live_orders o WHERE o.telegram_id=s.telegram_id AND o.side='buy'
      AND (o.status IN ('prepared','broadcasting','submitted','unknown') OR
        (o.status='confirmed' AND NOT EXISTS (SELECT 1 FROM sniper.live_order_fills ff WHERE ff.order_id=o.id))))
      <s.max_open_positions
    AND NOT (s.creator_policy='first' AND (SELECT count(*) FROM sniper.launches h WHERE h.creator=f.creator)>1)
    AND NOT (s.creator_policy='repeat' AND (SELECT count(*) FROM sniper.launches h WHERE h.creator=f.creator)<=1)
  ORDER BY f.event_slot DESC,f.transaction_index DESC,f.event_index DESC,f.mint
  LIMIT 100;
$function$;
REVOKE ALL ON FUNCTION sniper.first_launch_buy_candidates() FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION sniper.first_launch_buy_candidates() TO service_role;

NOTIFY pgrst,'reload schema';
COMMIT;
