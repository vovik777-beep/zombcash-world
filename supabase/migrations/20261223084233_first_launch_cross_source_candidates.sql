-- First Launch accepts independent launch and trade providers.
-- Applied to Production as migration 20261223084233.
CREATE OR REPLACE FUNCTION sniper.first_launch_buy_candidates()
 RETURNS TABLE(telegram_id bigint, mint text, launch_at timestamp with time zone, entry_at timestamp with time zone, entry_price_sol numeric, entry_trader text, max_trade_sol numeric, max_slippage_bps integer)
 LANGUAGE sql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
  SELECT
    s.telegram_id,
    f.mint,
    f.launch_at,
    f.event_at,
    f.price_sol,
    f.trader,
    s.max_trade_sol,
    s.max_slippage_bps
  FROM sniper.first_launch_buys f
  JOIN sniper.launches l
    ON l.mint=f.mint
   AND l.creator=f.creator
  JOIN sniper.user_settings s
    ON s.enabled IS TRUE
   AND s.mode='live'
   AND s.live_armed IS TRUE
   AND s.live_confirmed_at IS NOT NULL
  CROSS JOIN LATERAL (
    SELECT min(t.event_at) AS first_buy_at
    FROM sniper.token_trades t
    WHERE t.mint=f.mint
      AND t.side='buy'
      AND t.signature IS NOT NULL
  ) first_trade
  CROSS JOIN LATERAL (
    SELECT count(DISTINCT t.signature)::integer AS buy_count
    FROM sniper.token_trades t
    WHERE t.mint=f.mint
      AND t.side='buy'
      AND t.signature IS NOT NULL
      AND t.event_at >= first_trade.first_buy_at
      AND t.event_at <= first_trade.first_buy_at + interval '5 seconds'
      AND t.event_at <= pg_catalog.clock_timestamp()
  ) trade_window
  WHERE sniper.first_buy_only_active()
    AND coalesce((
      SELECT discovery_sources #>> '{new_launches,enabled}'
      FROM public.sniper_smart_money_source_settings
      WHERE singleton
    ), 'true')='true'
    AND CASE l.source
      WHEN 'pumpdev' THEN coalesce((
        SELECT discovery_sources #>> '{new_launches,sources,pumpdev}'
        FROM public.sniper_smart_money_source_settings WHERE singleton
      ), 'true')='true'
      WHEN 'pumpportal' THEN coalesce((
        SELECT discovery_sources #>> '{new_launches,sources,pumpportal_launches}'
        FROM public.sniper_smart_money_source_settings WHERE singleton
      ), 'true')='true'
      WHEN 'shrine' THEN true
      ELSE false
    END
    AND l.pool='pump'
    AND l.is_mayhem IS NOT TRUE
    AND first_trade.first_buy_at IS NOT NULL
    AND pg_catalog.clock_timestamp() >= first_trade.first_buy_at
    AND pg_catalog.clock_timestamp() < first_trade.first_buy_at + interval '5 seconds'
    AND trade_window.buy_count < 5
    AND f.received_at BETWEEN now()-interval '25 seconds' AND now()+interval '5 seconds'
    AND f.event_at BETWEEN now()-interval '15 seconds' AND now()
    AND f.price_sol > 0
    AND EXISTS (
      SELECT 1
      FROM sniper.wallets w
      WHERE w.telegram_id=s.telegram_id
        AND w.status='active'
        AND w.custody_mode='managed'
        AND w.vault_secret_id IS NOT NULL
    )
    AND NOT EXISTS (
      SELECT 1 FROM sniper.positions p
      WHERE p.telegram_id=s.telegram_id AND p.mint=f.mint
    )
    AND NOT EXISTS (
      SELECT 1 FROM sniper.live_orders o
      WHERE o.telegram_id=s.telegram_id AND o.mint=f.mint AND o.side='buy'
    )
    AND (
      SELECT count(*) FROM sniper.positions p
      WHERE p.telegram_id=s.telegram_id
        AND p.status IN ('buy_pending','open','sell_pending')
    ) + (
      SELECT count(*) FROM sniper.live_orders o
      WHERE o.telegram_id=s.telegram_id AND o.side='buy'
        AND (
          o.status IN ('prepared','broadcasting','submitted','unknown')
          OR (
            o.status='confirmed'
            AND NOT EXISTS (
              SELECT 1 FROM sniper.live_order_fills ff WHERE ff.order_id=o.id
            )
          )
        )
    ) < s.max_open_positions
  ORDER BY f.event_at ASC, f.received_at ASC, f.mint ASC
  LIMIT 100;
$function$;


CREATE OR REPLACE FUNCTION public.sniper_first_launch_event_candidates(p_event jsonb, p_source text)
 RETURNS TABLE(telegram_id bigint, mint text, launch_at timestamp with time zone, entry_at timestamp with time zone, entry_price_sol numeric, entry_trader text, max_trade_sol numeric, max_slippage_bps integer)
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE
  v_mint text;
  v_trader text;
  v_signature text;
  v_event_at timestamptz;
  v_launch record;
  v_config jsonb;
BEGIN
  IF NOT sniper.first_buy_only_active() THEN
    RETURN;
  END IF;
  IF p_event IS NULL OR jsonb_typeof(p_event) IS DISTINCT FROM 'object'
     OR coalesce(p_source,'') NOT IN ('pumpdev','pumpportal','shrine') THEN
    RAISE EXCEPTION 'invalid_first_launch_event';
  END IF;

  SELECT discovery_sources INTO v_config
  FROM public.sniper_smart_money_source_settings
  WHERE singleton;

  IF coalesce(v_config #>> '{new_launches,enabled}','true')='false' THEN
    RETURN;
  END IF;

  v_mint := coalesce(p_event->>'mint','');
  v_trader := nullif(p_event->>'trader','');
  v_signature := coalesce(p_event->>'signature','');
  IF v_mint !~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'
     OR (v_trader IS NOT NULL AND v_trader !~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$')
     OR length(v_signature) NOT BETWEEN 1 AND 128
     OR lower(coalesce(p_event->>'side','')) <> 'buy'
     OR NOT coalesce(pg_input_is_valid(p_event->>'eventAt','bigint'),false)
     OR NOT coalesce(pg_input_is_valid(p_event->>'solAmount','numeric'),false)
     OR NOT coalesce(pg_input_is_valid(p_event->>'tokenAmount','numeric'),false)
     OR NOT coalesce(pg_input_is_valid(p_event->>'priceSol','numeric'),false) THEN
    RAISE EXCEPTION 'invalid_first_launch_trade_event';
  END IF;

  IF (p_event->>'eventAt')::bigint NOT BETWEEN
       (extract(epoch FROM clock_timestamp()-interval '25 seconds')*1000)::bigint
       AND (extract(epoch FROM clock_timestamp()+interval '2 seconds')*1000)::bigint
     OR (p_event->>'solAmount')::numeric <= 0
     OR (p_event->>'tokenAmount')::numeric <= 0
     OR (p_event->>'priceSol')::numeric <= 0 THEN
    RETURN;
  END IF;
  v_event_at := to_timestamp((p_event->>'eventAt')::double precision/1000);

  -- p_source is the trade provider. Do not require it to equal l.source:
  -- PumpDev/PumpPortal launches may be traded first through Shrine.
  SELECT l.* INTO v_launch
  FROM sniper.launches l
  WHERE l.mint=v_mint
    AND l.pool='pump'
    AND l.is_mayhem IS NOT TRUE
    AND l.creator IS NOT NULL
    AND l.event_at <= v_event_at
    AND l.event_at >= v_event_at-interval '60 seconds'
    AND CASE l.source
      WHEN 'pumpdev' THEN coalesce(v_config #>> '{new_launches,sources,pumpdev}','true')='true'
      WHEN 'pumpportal' THEN coalesce(v_config #>> '{new_launches,sources,pumpportal_launches}','true')='true'
      WHEN 'shrine' THEN true
      ELSE false
    END
  LIMIT 1;
  IF NOT FOUND THEN
    RETURN;
  END IF;

  PERFORM public.sniper_trade_upsert(
    p_event || jsonb_build_object('source',p_source)
  );

  INSERT INTO sniper.first_launch_buys(
    mint, signature, creator, trader, launch_source,
    launch_at, event_at, sol_amount, price_sol, market_cap_sol
  )
  VALUES(
    v_mint, v_signature, v_launch.creator, v_trader, v_launch.source,
    v_launch.event_at, v_event_at,
    (p_event->>'solAmount')::numeric,
    (p_event->>'priceSol')::numeric,
    CASE WHEN coalesce(pg_input_is_valid(p_event->>'marketCapSol','numeric'),false)
         THEN (p_event->>'marketCapSol')::numeric END
  )
  ON CONFLICT ON CONSTRAINT first_launch_buys_pkey DO NOTHING;

  RETURN QUERY
  SELECT c.telegram_id,c.mint,c.launch_at,c.entry_at,c.entry_price_sol,
         c.entry_trader,c.max_trade_sol,c.max_slippage_bps
  FROM sniper.first_launch_buy_candidates() c
  WHERE c.mint=v_mint;
END;
$function$;


REVOKE ALL ON FUNCTION public.sniper_first_launch_event_candidates(jsonb,text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.sniper_first_launch_event_candidates(jsonb,text) TO service_role;
