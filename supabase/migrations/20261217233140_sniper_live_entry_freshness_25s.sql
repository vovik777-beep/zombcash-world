-- Live entry freshness: 25 seconds. Preserve trade size, slot limits and risk gates.
-- Restrict launch candidates to mints observed within the indexed recent-trade window.
-- Update the health-check predicate together with the candidate function.
DO $entry_upgrade$
DECLARE
  v_health jsonb;
  v_invalid integer;
BEGIN
  PERFORM pg_catalog.set_config('lock_timeout','3s',true);
  EXECUTE $candidate_ddl$
CREATE OR REPLACE FUNCTION public.sniper_live_entry_candidates()
 RETURNS TABLE(telegram_id bigint, mint text, launch_at timestamp with time zone, entry_at timestamp with time zone, entry_price_sol numeric, entry_trader text, max_trade_sol numeric, max_slippage_bps integer)
 LANGUAGE sql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
WITH fresh_mints AS MATERIALIZED (
  SELECT DISTINCT t.mint FROM sniper.token_trades t
  WHERE t.received_at >= pg_catalog.now()-interval '25 seconds'
    AND t.received_at <= pg_catalog.now()+interval '5 seconds'
    AND t.event_at >= pg_catalog.now()-interval '25 seconds'
    AND t.event_at <= pg_catalog.now()+interval '5 seconds'
    AND t.received_at-t.event_at <= interval '25 seconds'
),
eligible AS (
  SELECT
    s.telegram_id, s.max_trade_sol, s.max_slippage_bps,
    s.min_buy_count, s.buy_window_seconds,
    s.exclude_mayhem, s.require_socials, s.creator_policy,
    l.mint, l.creator, l.event_at AS launch_at
  FROM sniper.user_settings s
  JOIN sniper.wallets w
    ON w.telegram_id=s.telegram_id
   AND w.status='active'
   AND w.custody_mode='managed'
   AND w.vault_secret_id IS NOT NULL
  JOIN sniper.launches l
    ON l.received_at >= pg_catalog.now()-interval '24 hours'
   AND l.event_at <= pg_catalog.now()+interval '5 seconds'
  JOIN fresh_mints fm ON fm.mint=l.mint
  WHERE s.mode='live'
    AND s.enabled IS TRUE
    AND s.live_armed IS TRUE
    AND s.live_confirmed_at IS NOT NULL
    AND (NOT s.exclude_mayhem OR l.is_mayhem IS NOT TRUE)
    AND (NOT s.require_socials OR EXISTS (
      SELECT 1 FROM sniper.token_social_status ss
      WHERE ss.mint=l.mint AND ss.has_socials IS TRUE
    ))
    AND NOT EXISTS (
      SELECT 1 FROM sniper.positions p
      WHERE p.telegram_id=s.telegram_id AND p.mint=l.mint
    )
    AND NOT EXISTS (
      SELECT 1 FROM sniper.live_orders o
      WHERE o.telegram_id=s.telegram_id AND o.mint=l.mint AND o.side='buy'
    )
    AND (
      (SELECT count(*) FROM sniper.positions p
       WHERE p.telegram_id=s.telegram_id
         AND p.status IN ('buy_pending','open','sell_pending'))
      +
      (SELECT count(*) FROM sniper.live_orders o
       WHERE o.telegram_id=s.telegram_id AND o.side='buy'
         AND (o.status IN ('prepared','broadcasting','submitted','unknown')
           OR (o.status='confirmed' AND NOT EXISTS (
             SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id
           )))
      )
    ) < s.max_open_positions
    AND NOT (s.creator_policy='first' AND l.creator IS NOT NULL
      AND (SELECT count(*) FROM sniper.launches h WHERE h.creator=l.creator)>1)
    AND NOT (s.creator_policy='repeat' AND (l.creator IS NULL
      OR (SELECT count(*) FROM sniper.launches h WHERE h.creator=l.creator)<=1))
),
early_base AS (
  SELECT e.*, fb.event_at AS first_buy_at, fb.received_at AS first_buy_received_at,
         fb.price_sol AS first_buy_price, fb.trader AS first_buy_trader
  FROM eligible e
  CROSS JOIN LATERAL (
    SELECT t.event_at,t.received_at,t.price_sol,t.trader
    FROM sniper.token_trades t
    WHERE t.mint=e.mint AND t.side='buy'
      AND t.price_sol>0 AND t.sol_amount>=0.001
      AND t.event_at>=e.launch_at
      AND (e.creator IS NULL OR t.trader IS DISTINCT FROM e.creator)
    ORDER BY t.event_at,t.id
    LIMIT 1
  ) fb
  WHERE fb.event_at BETWEEN pg_catalog.now()-interval '25 seconds'
                        AND pg_catalog.now()
    AND fb.received_at>=pg_catalog.now()-interval '25 seconds'
    AND fb.received_at<=pg_catalog.now()+interval '5 seconds'
    AND fb.received_at-fb.event_at<=interval '25 seconds'
),
early_signal AS (
  SELECT
    e.telegram_id,e.mint,e.launch_at,
    sig.entry_at,sig.entry_price,sig.entry_trader,
    e.max_trade_sol,e.max_slippage_bps
  FROM early_base e
  CROSS JOIN LATERAL (
    SELECT
      (array_agg(t.event_at ORDER BY t.event_at DESC,t.id DESC))[1] AS entry_at,
      (array_agg(t.price_sol ORDER BY t.event_at DESC,t.id DESC))[1] AS entry_price,
      (array_agg(t.trader ORDER BY t.event_at DESC,t.id DESC))[1] AS entry_trader,
      count(DISTINCT t.trader) FILTER (WHERE t.side='buy' AND t.trader IS NOT NULL) AS buyers,
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side='buy'),0) AS buy_sol,
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side='sell'),0) AS sell_sol,
      max(t.event_at) AS latest_event,
      (array_agg(t.side ORDER BY t.event_at DESC,t.id DESC))[1] AS latest_side,
      coalesce(max(per_buyer.buy_sol),0) AS top_buyer_sol
    FROM sniper.token_trades t
    LEFT JOIN LATERAL (
      SELECT sum(x.sol_amount) AS buy_sol
      FROM sniper.token_trades x
      WHERE x.mint=e.mint AND x.side='buy' AND x.trader=t.trader
        AND x.event_at>=e.first_buy_at
        AND x.event_at<=e.first_buy_at+pg_catalog.make_interval(secs=>greatest(5,coalesce(e.buy_window_seconds,15)))
        AND x.received_at>=pg_catalog.now()-interval '25 seconds'
        AND x.received_at<=pg_catalog.now()+interval '5 seconds'
    ) per_buyer ON t.side='buy' AND t.trader IS NOT NULL
    WHERE t.mint=e.mint
      AND t.event_at>=e.first_buy_at
      AND t.event_at<=e.first_buy_at+pg_catalog.make_interval(secs=>greatest(5,coalesce(e.buy_window_seconds,15)))
      AND t.event_at<=pg_catalog.now()+interval '5 seconds'
      AND t.received_at>=pg_catalog.now()-interval '25 seconds'
      AND t.received_at<=pg_catalog.now()+interval '5 seconds'
      AND t.received_at-t.event_at<=interval '25 seconds'
      AND (e.creator IS NULL OR t.trader IS DISTINCT FROM e.creator)
  ) sig
  WHERE sig.buyers>=greatest(3,coalesce(e.min_buy_count,3))
    AND sig.buy_sol>=greatest(0.01::numeric,2*sig.sell_sol)
    AND sig.top_buyer_sol<=0.60*sig.buy_sol
    AND sig.latest_side='buy'
    AND sig.entry_price>0
),
momentum_base AS (
  SELECT e.*,
    stats.buyers,stats.buy_sol,stats.sell_sol,stats.top_buyer_sol,
    stats.latest_side,stats.entry_at,stats.entry_price,stats.entry_trader,
    stats.baseline_price
  FROM eligible e
  CROSS JOIN LATERAL (
    SELECT
      count(DISTINCT t.trader) FILTER (WHERE t.side='buy' AND t.trader IS NOT NULL
        AND t.price_sol>0 AND t.sol_amount>=0.001
        AND (e.creator IS NULL OR t.trader IS DISTINCT FROM e.creator)) AS buyers,
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side='buy'
        AND (e.creator IS NULL OR t.trader IS DISTINCT FROM e.creator)),0) AS buy_sol,
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side='sell'),0) AS sell_sol,
      coalesce(max(concentration.buy_sol),0) AS top_buyer_sol,
      (array_agg(t.side ORDER BY t.event_at DESC,t.id DESC))[1] AS latest_side,
      (array_agg(t.event_at ORDER BY t.event_at DESC,t.id DESC))[1] AS entry_at,
      (array_agg(t.price_sol ORDER BY t.event_at DESC,t.id DESC))[1] AS entry_price,
      (array_agg(t.trader ORDER BY t.event_at DESC,t.id DESC))[1] AS entry_trader,
      (array_agg(t.price_sol ORDER BY t.event_at,t.id)
        FILTER (WHERE t.side='buy' AND t.price_sol>0
          AND (e.creator IS NULL OR t.trader IS DISTINCT FROM e.creator)))[1] AS baseline_price
    FROM sniper.token_trades t
    LEFT JOIN LATERAL (
      SELECT sum(x.sol_amount) AS buy_sol
      FROM sniper.token_trades x
      WHERE x.mint=e.mint AND x.side='buy' AND x.trader=t.trader
        AND x.event_at>=pg_catalog.now()-interval '25 seconds'
        AND x.received_at>=pg_catalog.now()-interval '25 seconds'
        AND x.received_at<=pg_catalog.now()+interval '5 seconds'
        AND x.received_at-x.event_at<=interval '25 seconds'
    ) concentration ON t.side='buy' AND t.trader IS NOT NULL
    WHERE t.mint=e.mint
      AND t.event_at>=pg_catalog.now()-interval '25 seconds'
      AND t.event_at<=pg_catalog.now()+interval '5 seconds'
      AND t.received_at>=pg_catalog.now()-interval '25 seconds'
      AND t.received_at<=pg_catalog.now()+interval '5 seconds'
      AND t.received_at-t.event_at<=interval '25 seconds'
  ) stats
),
momentum_signal AS (
  SELECT
    m.telegram_id,m.mint,m.launch_at,m.entry_at,
    m.entry_price,m.entry_trader,m.max_trade_sol,m.max_slippage_bps
  FROM momentum_base m
  WHERE m.buyers>=greatest(3,coalesce(m.min_buy_count,3))
    AND m.buy_sol>=greatest(0.03::numeric,1.5*m.sell_sol)
    AND m.top_buyer_sol<=0.70*m.buy_sol
    AND m.latest_side='buy'
    AND m.baseline_price>0
    AND m.entry_price BETWEEN m.baseline_price*1.02 AND m.baseline_price*1.40
)
SELECT * FROM early_signal
UNION ALL
SELECT m.* FROM momentum_signal m
WHERE NOT EXISTS (
  SELECT 1 FROM early_signal e
  WHERE e.telegram_id=m.telegram_id AND e.mint=m.mint
)
ORDER BY entry_at DESC, mint ASC
LIMIT 100;
$function$;
$candidate_ddl$;
  EXECUTE $health_ddl$
CREATE OR REPLACE FUNCTION public.sniper_live_engine_health()
 RETURNS jsonb
 LANGUAGE plpgsql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE
  v_result jsonb;
  v_checks jsonb;
  v_entry_ok boolean;
  v_paper_source text;
  v_entry_source text;
BEGIN
  v_result := public.sniper_live_engine_health_legacy();
  v_checks := v_result -> 'checks';

  SELECT p.prosrc INTO v_paper_source
  FROM pg_catalog.pg_proc p
  WHERE p.oid = pg_catalog.to_regprocedure('public.sniper_paper_engine_process(text)');

  SELECT p.prosrc INTO v_entry_source
  FROM pg_catalog.pg_proc p
  WHERE p.oid = pg_catalog.to_regprocedure('public.sniper_live_entry_candidates()');

  -- Validate the current dual early/momentum implementation rather than
  -- obsolete aliases from an earlier candidate-function revision.
  v_entry_ok :=
    pg_catalog.strpos(coalesce(v_paper_source, ''), 'min_buy_count') > 0
    AND pg_catalog.strpos(coalesce(v_entry_source, ''), 'count(DISTINCT t.trader)') > 0
    AND pg_catalog.strpos(coalesce(v_entry_source, ''), 's.min_buy_count') > 0
    AND pg_catalog.strpos(coalesce(v_entry_source, ''), 's.buy_window_seconds') > 0
    AND pg_catalog.strpos(coalesce(v_entry_source, ''), 't.trader IS DISTINCT FROM e.creator') > 0
    AND pg_catalog.strpos(coalesce(v_entry_source, ''), 't.received_at-t.event_at<=interval ''25 seconds''') > 0
    AND pg_catalog.strpos(coalesce(v_entry_source, ''), 'interval ''25 seconds''') > 0
    AND pg_catalog.strpos(coalesce(v_entry_source, ''), 'greatest(0.01::numeric,2*sig.sell_sol)') > 0
    AND pg_catalog.strpos(coalesce(v_entry_source, ''), 'greatest(0.03::numeric,1.5*m.sell_sol)') > 0
    AND pg_catalog.strpos(coalesce(v_entry_source, ''), 'sig.top_buyer_sol<=0.60*sig.buy_sol') > 0
    AND pg_catalog.strpos(coalesce(v_entry_source, ''), 'm.top_buyer_sol<=0.70*m.buy_sol') > 0;

  v_checks := pg_catalog.jsonb_set(
    v_checks, '{entry_buy_count_filter}', pg_catalog.to_jsonb(v_entry_ok), true
  );

  v_result := pg_catalog.jsonb_set(v_result, '{checks}', v_checks, true);
  v_result := pg_catalog.jsonb_set(
    v_result,
    '{ready}',
    pg_catalog.to_jsonb(
      NOT EXISTS (
        SELECT 1
        FROM pg_catalog.jsonb_each(v_checks) AS item(key, value)
        WHERE item.value IS DISTINCT FROM 'true'::jsonb
      )
    ),
    true
  );

  RETURN v_result;
END;
$function$;
$health_ddl$;
  v_health := public.sniper_live_engine_health();
  IF v_health->>'ready' IS DISTINCT FROM 'true' THEN
    RAISE EXCEPTION 'Live engine readiness failed; reverting entry upgrade';
  END IF;
  IF pg_catalog.has_function_privilege('anon','public.sniper_live_entry_candidates()','EXECUTE')
     OR pg_catalog.has_function_privilege('authenticated','public.sniper_live_entry_candidates()','EXECUTE')
     OR NOT pg_catalog.has_function_privilege('service_role','public.sniper_live_entry_candidates()','EXECUTE') THEN
    RAISE EXCEPTION 'Unexpected entry candidate RPC grants; reverting entry upgrade';
  END IF;
  SELECT count(*) INTO v_invalid
  FROM public.sniper_live_entry_candidates() c
  WHERE c.entry_at IS NULL OR c.entry_at < pg_catalog.now()-interval '25 seconds'
    OR c.entry_at > pg_catalog.now()+interval '5 seconds'
    OR c.entry_price_sol IS NULL OR c.entry_price_sol<=0;
  IF v_invalid<>0 THEN
    RAISE EXCEPTION 'Entry candidate validation failed; reverting entry upgrade';
  END IF;
END;
$entry_upgrade$;
