-- Stage the NEW LAUNCHES first-buy capture; leave disabled until the matching runtime is deployed.
BEGIN;
SET LOCAL lock_timeout='3s';
ALTER TABLE public.sniper_smart_money_source_settings
  ADD COLUMN IF NOT EXISTS first_buy_only_enabled boolean NOT NULL DEFAULT false;

CREATE TABLE IF NOT EXISTS sniper.first_launch_buys (
  mint text PRIMARY KEY,
  signature text NOT NULL,
  creator text NOT NULL,
  trader text NOT NULL,
  launch_source text NOT NULL,
  launch_at timestamptz NOT NULL,
  event_at timestamptz NOT NULL,
  received_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  sol_amount numeric NOT NULL CHECK (sol_amount>0),
  price_sol numeric NOT NULL CHECK (price_sol>0),
  market_cap_sol numeric,
  aggregator_at timestamptz,
  liquidity_usd numeric,
  market_cap_usd numeric,
  volume_m5_usd numeric,
  buys_m5 integer,
  sells_m5 integer
);
CREATE INDEX IF NOT EXISTS first_launch_buys_received_idx ON sniper.first_launch_buys(received_at);
ALTER TABLE sniper.first_launch_buys ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE sniper.first_launch_buys FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE sniper.first_launch_buys TO service_role;

-- Do not silently change a simultaneously enabled Paper strategy.
CREATE OR REPLACE FUNCTION sniper.first_buy_only_active()
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
  SELECT coalesce((SELECT first_buy_only_enabled
       FROM public.sniper_smart_money_source_settings WHERE singleton),false)
     AND NOT EXISTS (SELECT 1 FROM sniper.user_settings WHERE mode='paper' AND enabled IS TRUE);
$$;
REVOKE ALL ON FUNCTION sniper.first_buy_only_active() FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION sniper.first_buy_only_active() TO service_role;

CREATE OR REPLACE FUNCTION public.sniper_signal_capture_config()
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
 SELECT jsonb_build_object(
   'first_buy_only_enabled', sniper.first_buy_only_active(),
   'discovery_sources', coalesce((SELECT discovery_sources FROM public.sniper_smart_money_source_settings WHERE singleton),'{}'::jsonb),
   'updated_at', (SELECT updated_at FROM public.sniper_smart_money_source_settings WHERE singleton),
   'dex_live_enabled', EXISTS (
       SELECT 1 FROM sniper.dex_live_settings d JOIN sniper.user_settings s USING (telegram_id)
       WHERE d.enabled AND s.enabled AND s.mode='live' AND s.live_armed AND s.live_confirmed_at IS NOT NULL
   )
 );
$$;
REVOKE ALL ON FUNCTION public.sniper_signal_capture_config() FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_signal_capture_config() TO service_role;

-- Exactly one first observed, independent BUY per mint; a tiny first buy still
-- claims the token. Persist one existing-format tick for compatibility only.
CREATE OR REPLACE FUNCTION public.sniper_first_launch_buy_capture_batch(p_rows jsonb)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE item jsonb; l jsonb; t jsonb; stamp timestamptz; start_stamp timestamptz;
        v_count integer:=0; n integer; v_config jsonb;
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
  stamp:=to_timestamp((t->>'eventAt')::double precision/1000);
  start_stamp:=to_timestamp((l->>'eventAt')::double precision/1000);
  IF stamp NOT BETWEEN clock_timestamp()-interval '25 seconds' AND clock_timestamp()+interval '2 seconds'
     OR stamp NOT BETWEEN start_stamp AND start_stamp+interval '60 seconds' THEN CONTINUE; END IF;
  -- Idempotent across feed shards, concurrent providers and restarts.
  INSERT INTO sniper.first_launch_buys(mint,signature,creator,trader,launch_source,launch_at,event_at,sol_amount,price_sol,market_cap_sol)
  VALUES(l->>'mint',t->>'signature',l->>'creator',t->>'trader',l->>'source',start_stamp,stamp,
          (t->>'solAmount')::numeric,(t->>'priceSol')::numeric,
          CASE WHEN jsonb_typeof(t->'marketCapSol')='number' THEN (t->>'marketCapSol')::numeric END)
  ON CONFLICT(mint) DO NOTHING;
  GET DIAGNOSTICS n=ROW_COUNT;
  IF n=1 THEN
    PERFORM public.sniper_launch_upsert(l);
    PERFORM public.sniper_trade_upsert(t);
    v_count:=v_count+1;
  END IF;
 END LOOP;
 -- Bounded expiry; the index avoids a market-history scan. This table keeps only
 -- first-buy signal metadata, never fills or order history.
 DELETE FROM sniper.first_launch_buys f USING (
    SELECT mint FROM sniper.first_launch_buys
    WHERE received_at<clock_timestamp()-interval '3 hours'
    ORDER BY received_at LIMIT 128
 ) expired WHERE expired.mint=f.mint;
 RETURN jsonb_build_object('ok',true,'inserted',v_count);
END;
$$;
REVOKE ALL ON FUNCTION public.sniper_first_launch_buy_capture_batch(jsonb) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_first_launch_buy_capture_batch(jsonb) TO service_role;

-- Snapshot only the metrics necessary to select a first-buy signal. Do not call
-- the broad discovery metrics refresh or fabricate zeros for missing providers.
CREATE OR REPLACE FUNCTION public.sniper_first_launch_buy_snapshot_batch(p_rows jsonb)
RETURNS integer LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE item jsonb; n integer; written integer:=0;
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
  THEN CONTINUE; END IF;
  IF (item->>'liquidity_usd')::numeric<=0 OR (item->>'market_cap_usd')::numeric<=0
     OR (item->>'volume_m5_usd')::numeric<=0 OR (item->>'buys_m5')::integer<1 OR (item->>'sells_m5')::integer<0
  THEN CONTINUE; END IF;
  UPDATE sniper.first_launch_buys f SET
       aggregator_at=clock_timestamp(),
       liquidity_usd=(item->>'liquidity_usd')::numeric,
       market_cap_usd=(item->>'market_cap_usd')::numeric,
       volume_m5_usd=(item->>'volume_m5_usd')::numeric,
       buys_m5=(item->>'buys_m5')::integer,
       sells_m5=(item->>'sells_m5')::integer
  WHERE f.mint=item->>'mint' AND f.signature=item->>'signature'
    AND f.event_at>=clock_timestamp()-interval '25 seconds'
    AND f.aggregator_at IS NULL;
  GET DIAGNOSTICS n=ROW_COUNT; written:=written+n;
 END LOOP;
 RETURN written;
END;
$$;
REVOKE ALL ON FUNCTION public.sniper_first_launch_buy_snapshot_batch(jsonb) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_first_launch_buy_snapshot_batch(jsonb) TO service_role;

-- Same capacity, wallet, social, creator, mayhem and no-repeat protections as
-- the original New Launches lane. Aggregator transaction counts are not unique wallets.
-- The 0.2 SOL minimum and 1,800 USD cap are deliberately conservative;
-- no high-cap expansion without the previous wallet-concentration checks.
CREATE OR REPLACE FUNCTION sniper.first_launch_buy_candidates()
RETURNS TABLE(telegram_id bigint,mint text,launch_at timestamptz,entry_at timestamptz,
 entry_price_sol numeric,entry_trader text,max_trade_sol numeric,max_slippage_bps integer)
LANGUAGE sql SECURITY DEFINER SET search_path TO '' AS $$
 SELECT s.telegram_id,f.mint,f.launch_at,f.event_at,f.price_sol,f.trader,s.max_trade_sol,s.max_slippage_bps
 FROM sniper.first_launch_buys f
 JOIN sniper.launches l ON l.mint=f.mint AND l.creator=f.creator
 JOIN sniper.user_settings s ON s.enabled AND s.mode='live' AND s.live_armed AND s.live_confirmed_at IS NOT NULL
 JOIN sniper.sol_usd_price fx ON fx.singleton_id=1 AND fx.updated_at>=now()-interval '60 seconds' AND fx.price_usd>0
 WHERE sniper.first_buy_only_active()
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
 ORDER BY f.event_at DESC,f.mint
 LIMIT 100
$$;
REVOKE ALL ON FUNCTION sniper.first_launch_buy_candidates() FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION sniper.first_launch_buy_candidates() TO service_role;

-- Keep the deployed legacy SQL verbatim for offline/Paper/rollback operation.
DO $backup$
DECLARE original text;
BEGIN
 IF to_regprocedure('sniper.legacy_live_entry_candidates_before_first_buy()') IS NULL THEN
  SELECT pg_get_functiondef('public.sniper_live_entry_candidates()'::regprocedure) INTO original;
  IF strpos(original,'FUNCTION public.sniper_live_entry_candidates()')=0 THEN
    RAISE EXCEPTION 'first-buy migration: unexpected candidate function definition';
  END IF;
  EXECUTE replace(original,'FUNCTION public.sniper_live_entry_candidates()','FUNCTION sniper.legacy_live_entry_candidates_before_first_buy()');
 END IF;
END;
$backup$;
REVOKE ALL ON FUNCTION sniper.legacy_live_entry_candidates_before_first_buy() FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION sniper.legacy_live_entry_candidates_before_first_buy() TO service_role;

CREATE OR REPLACE FUNCTION public.sniper_live_entry_candidates()
RETURNS TABLE(telegram_id bigint,mint text,launch_at timestamptz,entry_at timestamptz,
 entry_price_sol numeric,entry_trader text,max_trade_sol numeric,max_slippage_bps integer)
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
 IF sniper.first_buy_only_active() THEN
   RETURN QUERY SELECT * FROM sniper.first_launch_buy_candidates();
 ELSE
   RETURN QUERY SELECT * FROM sniper.legacy_live_entry_candidates_before_first_buy();
 END IF;
END;
$$;
REVOKE ALL ON FUNCTION public.sniper_live_entry_candidates() FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_entry_candidates() TO service_role;

-- An isolated DEX caller marks its transaction. Boost already has its own
-- authorization marker. Revalidate the first-buy candidate inside the common
-- order prepare account lock; all existing order/risk/SELL code is unchanged.
DO $patch$
DECLARE original text; p_start int; p_end int; old_guard text; marker text;
BEGIN
 SELECT pg_get_functiondef('public.sniper_live_dex_order_prepare(bigint,uuid,text,text,numeric,text)'::regprocedure) INTO original;
 IF strpos(original,'app.sniper_first_buy_dex_route')=0 THEN
  marker:='result := public.sniper_live_order_prepare(';
  IF strpos(original,marker)=0 THEN RAISE EXCEPTION 'first-buy migration: unexpected DEX prepare definition'; END IF;
  EXECUTE replace(original,marker,
   'PERFORM pg_catalog.set_config(''app.sniper_first_buy_dex_route'',''on'',true);' || E'\n ' || marker);
 END IF;
 SELECT pg_get_functiondef('public.sniper_live_order_prepare(bigint,uuid,text,text,numeric,text)'::regprocedure) INTO original;
 IF strpos(original,'sniper.first_launch_buy_candidates()')=0 THEN
  p_start:=strpos(original,'v_market_now := pg_catalog.clock_timestamp();');
  marker:='RAISE EXCEPTION ''live_entry_sell_pressure'';';
  p_end:=strpos(original,marker);
  IF p_start=0 OR p_end<=p_start OR strpos(substr(original,p_end), 'END IF;')=0
    OR strpos(original,'app.sniper_boost_listing_authorized')=0
  THEN RAISE EXCEPTION 'first-buy migration: unexpected shared prepare definition'; END IF;
  p_end:=p_end+strpos(substr(original,p_end),'END IF;')-1+length('END IF;');
  old_guard:=substr(original,p_start,p_end-p_start);
  EXECUTE overlay(original PLACING
   'IF sniper.first_buy_only_active() AND pg_catalog.current_setting(''app.sniper_first_buy_dex_route'',true) IS DISTINCT FROM ''on'' THEN' || E'\n'
   || ' IF NOT EXISTS (SELECT 1 FROM sniper.first_launch_buy_candidates() c WHERE c.telegram_id=p_telegram_id AND c.mint=p_mint AND c.max_trade_sol=p_amount) THEN RAISE EXCEPTION ''first_launch_buy_signal_stale_or_unavailable''; END IF;' || E'\n'
   || ' ELSE ' || old_guard || E'\n END IF;'
   FROM p_start FOR p_end-p_start);
 END IF;
END;
$patch$;
NOTIFY pgrst,'reload schema';
COMMIT;
