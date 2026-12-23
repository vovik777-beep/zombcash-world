-- Direct, event-scoped First Launch candidate path.
-- Keeps the existing candidate function as the single authoritative 3s/5-buy gate.
CREATE OR REPLACE FUNCTION public.sniper_first_launch_event_candidates(
  p_event jsonb,
  p_source text
)
RETURNS TABLE(
  telegram_id bigint,
  mint text,
  launch_at timestamptz,
  entry_at timestamptz,
  entry_price_sol numeric,
  entry_trader text,
  max_trade_sol numeric,
  max_slippage_bps integer
)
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
BEGIN
  IF NOT sniper.first_buy_only_active() THEN
    RETURN;
  END IF;
  IF p_event IS NULL OR jsonb_typeof(p_event) IS DISTINCT FROM 'object'
     OR p_source NOT IN ('pumpdev','pumpportal','shrine') THEN
    RAISE EXCEPTION 'invalid_first_launch_event';
  END IF;

  v_mint := coalesce(p_event->>'mint','');
  v_trader := nullif(p_event->>'trader','');
  v_signature := coalesce(p_event->>'signature','');
  IF v_mint !~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'
     OR (v_trader IS NOT NULL AND v_trader !~ '^[1-9A-HJ-NP-Za-km-z]{32,44}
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

  SELECT l.* INTO v_launch
  FROM sniper.launches l
  WHERE l.mint=v_mint
    AND l.pool='pump'
    AND l.is_mayhem IS NOT TRUE
    AND l.creator IS NOT NULL
    AND l.source=p_source
    AND l.event_at <= v_event_at
    AND l.event_at >= v_event_at-interval '60 seconds'
  LIMIT 1;
  IF NOT FOUND THEN
    RETURN;
  END IF;

  -- Persist the raw BUY synchronously in this transaction. The existing
  -- order-prepare RPC will independently re-check the 3s / five-signature gate.
  PERFORM public.sniper_trade_upsert(
    p_event || jsonb_build_object('source',p_source)
  );

  INSERT INTO sniper.first_launch_buys(
    mint, signature, creator, trader, launch_source,
    launch_at, event_at, sol_amount, price_sol, market_cap_sol
  )
  VALUES(
    v_mint, v_signature, v_launch.creator, v_trader, p_source,
    v_launch.event_at, v_event_at,
    (p_event->>'solAmount')::numeric,
    (p_event->>'priceSol')::numeric,
    CASE WHEN coalesce(p_event->>'marketCapSol','') ~ '^[0-9]+(\\.[0-9]+)?$'
         THEN (p_event->>'marketCapSol')::numeric END
  )
  ON CONFLICT(mint) DO NOTHING;

  RETURN QUERY
  SELECT c.telegram_id,c.mint,c.launch_at,c.entry_at,c.entry_price_sol,
         c.entry_trader,c.max_trade_sol,c.max_slippage_bps
  FROM sniper.first_launch_buy_candidates() c
  WHERE c.mint=v_mint;
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_first_launch_event_candidates(jsonb,text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.sniper_first_launch_event_candidates(jsonb,text) TO service_role;
)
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

  SELECT l.* INTO v_launch
  FROM sniper.launches l
  WHERE l.mint=v_mint
    AND l.pool='pump'
    AND l.is_mayhem IS NOT TRUE
    AND l.creator IS NOT NULL
    AND l.source=p_source
    AND l.event_at <= v_event_at
    AND l.event_at >= v_event_at-interval '60 seconds'
  LIMIT 1;
  IF NOT FOUND THEN
    RETURN;
  END IF;

  -- Persist the raw BUY synchronously in this transaction. The existing
  -- order-prepare RPC will independently re-check the 3s / five-signature gate.
  PERFORM public.sniper_trade_upsert(
    p_event || jsonb_build_object('source',p_source)
  );

  INSERT INTO sniper.first_launch_buys(
    mint, signature, creator, trader, launch_source,
    launch_at, event_at, sol_amount, price_sol, market_cap_sol
  )
  VALUES(
    v_mint, v_signature, v_launch.creator, v_trader, p_source,
    v_launch.event_at, v_event_at,
    (p_event->>'solAmount')::numeric,
    (p_event->>'priceSol')::numeric,
    CASE WHEN coalesce(p_event->>'marketCapSol','') ~ '^[0-9]+(\\.[0-9]+)?$'
         THEN (p_event->>'marketCapSol')::numeric END
  )
  ON CONFLICT(mint) DO NOTHING;

  RETURN QUERY
  SELECT c.telegram_id,c.mint,c.launch_at,c.entry_at,c.entry_price_sol,
         c.entry_trader,c.max_trade_sol,c.max_slippage_bps
  FROM sniper.first_launch_buy_candidates() c
  WHERE c.mint=v_mint;
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_first_launch_event_candidates(jsonb,text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.sniper_first_launch_event_candidates(jsonb,text) TO service_role;
