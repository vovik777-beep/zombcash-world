-- Distinguish rapid growth, chronological reversal and a confirmed new base.
-- No time-based lockout: decisions use fresh observations, not 5m/30m waits.
BEGIN;
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '30s';

-- Arrays are chronological, one real observation per 250ms bucket. Never
-- compare quote marks with trade ticks from different price sources.
CREATE OR REPLACE FUNCTION sniper.vertical_price_phase(
  p_prices numeric[], p_times timestamptz[], p_now timestamptz,
  p_base numeric, p_multiple numeric
) RETURNS TABLE(spike boolean,reversal boolean,recovered boolean,orderly boolean,
                recovery_at timestamptz,orderly_at timestamptz,
                latest_price numeric,latest_at timestamptz,peak_price numeric,peak_at timestamptz)
LANGUAGE plpgsql IMMUTABLE SET search_path TO '' AS $phase$
DECLARE
  n integer := coalesce(cardinality(p_prices),0);
  i integer; peak_i integer := 1; low_i integer := 1; trough_i integer;
  global_peak_i integer := 1; surge_peak_i integer := 1; running_low_i integer := 1;
  surge_ratio numeric := 1;
  base_i integer; peak numeric; base numeric;
  downs integer := 0; fades integer := 0; gentle_ups integer := 0;
  rising integer := 0; steady_low numeric; steady_high numeric;
BEGIN
  spike:=false; reversal:=false; recovered:=false; orderly:=false;
  IF n=0 OR n IS DISTINCT FROM cardinality(p_times) OR p_now IS NULL THEN
    RETURN NEXT; RETURN;
  END IF;
  FOR i IN 1..n LOOP
    IF p_prices[i] IS NULL OR p_prices[i]<=0 OR p_prices[i]>='Infinity'::numeric OR p_times[i] IS NULL
       OR p_times[i]>p_now OR (i>1 AND p_times[i]<=p_times[i-1]) THEN
      RETURN NEXT; RETURN;
    END IF;
    IF p_prices[i]>=p_prices[global_peak_i] THEN global_peak_i:=i; END IF;
    IF p_prices[i]<p_prices[running_low_i] THEN running_low_i:=i; END IF;
    IF p_prices[i]/p_prices[running_low_i]>=surge_ratio THEN
      surge_ratio:=p_prices[i]/p_prices[running_low_i]; surge_peak_i:=i;
    END IF;
  END LOOP;
  latest_price:=p_prices[n]; latest_at:=p_times[n];
  peak_price:=p_prices[global_peak_i]; peak_at:=p_times[global_peak_i];
  -- For an entry, detect a 4x leg even if an earlier, unrelated price was
  -- higher. An exit uses the absolute price peak relative to actual entry.
  peak_i:=CASE WHEN p_base IS NULL AND surge_ratio>=p_multiple THEN surge_peak_i ELSE global_peak_i END;
  peak:=p_prices[peak_i];
  FOR i IN 1..peak_i LOOP
    IF p_prices[i]<p_prices[low_i] THEN low_i:=i; END IF;
  END LOOP;
  base:=CASE WHEN p_base>0 THEN p_base ELSE p_prices[low_i] END;
  spike:=coalesce(peak>=base*p_multiple AND (p_base>0 OR low_i<peak_i),false);
  IF n<2 OR latest_at<p_now-interval '10 seconds' THEN RETURN NEXT; RETURN; END IF;

  -- With chronological arrays, a lower price than the previous observation
  -- is a DOWN tick. Only transitions after the actual peak count as reversal.
  FOR i IN greatest(2,n-5)..n LOOP
    IF i>peak_i AND p_prices[i]<p_prices[i-1] THEN downs:=downs+1; END IF;
  END LOOP;
  FOR i IN greatest(2,n-2)..n LOOP
    IF i>peak_i AND p_prices[i]<=p_prices[i-1] THEN fades:=fades+1; END IF;
  END LOOP;
  IF n>=5 THEN
    FOR i IN greatest(2,n-11)..n-3 LOOP
      IF p_prices[i]>p_prices[i-1] AND p_prices[i]<=p_prices[i-1]*1.015 THEN
        gentle_ups:=gentle_ups+1;
      END IF;
    END LOOP;
  END IF;
  reversal:=spike AND peak_i<n AND latest_price<peak AND latest_price<=p_prices[n-1]
      AND (downs>=3 OR (downs>=2 AND latest_price<=peak*0.90)
        OR (gentle_ups>=6 AND fades>=2 AND downs>=1
          AND p_times[n]-p_times[greatest(1,n-3)]>=interval '3 seconds'));

  -- A high-growth token is not banned for minutes. Re-entry needs an observed
  -- pullback and a genuine new rising base below the previous peak. No elapsed
  -- timer by itself ever authorizes a purchase.
  trough_i:=peak_i;
  FOR i IN peak_i..n LOOP
    IF p_prices[i]<=p_prices[trough_i] THEN trough_i:=i; END IF;
  END LOOP;
  IF trough_i<n THEN
    FOR i IN greatest(trough_i+1,n-3)..n LOOP
      IF p_prices[i]>p_prices[i-1] THEN rising:=rising+1; END IF;
    END LOOP;
    recovered:=NOT reversal AND trough_i>peak_i AND p_prices[trough_i]<=peak*0.90
      AND rising>=2 AND latest_price>=p_prices[n-1]
      AND latest_price BETWEEN p_prices[trough_i]*1.002 AND p_prices[trough_i]*1.20
      AND latest_price<=peak*0.98
      AND latest_at-p_times[trough_i]>=interval '3 seconds';
    IF recovered THEN recovery_at:=p_times[trough_i]; END IF;
  END IF;

  -- An old verified launch run-up is context, not a lifetime ban. A new orderly
  -- base is measured over the last 12s (at least three seconds of observations).
  base_i:=n;
  FOR i IN 1..n LOOP
    IF p_times[i]>=p_now-interval '12 seconds' THEN base_i:=i; EXIT; END IF;
  END LOOP;
  steady_low:=p_prices[base_i]; steady_high:=p_prices[base_i]; rising:=0;
  FOR i IN base_i..n LOOP
    steady_low:=least(steady_low,p_prices[i]); steady_high:=greatest(steady_high,p_prices[i]);
    IF i>base_i AND p_prices[i]>p_prices[i-1] THEN rising:=rising+1; END IF;
  END LOOP;
  orderly:=NOT reversal AND NOT spike AND rising>=2 AND latest_price>=p_prices[n-1]
    AND steady_high<=steady_low*1.20
    AND latest_price>=p_prices[base_i]*1.002
    AND latest_at-p_times[base_i]>=interval '3 seconds';
  IF orderly THEN orderly_at:=p_times[base_i]; END IF;
  RETURN NEXT;
END;
$phase$;
REVOKE ALL ON FUNCTION sniper.vertical_price_phase(numeric[],timestamptz[],timestamptz,numeric,numeric)
  FROM PUBLIC,anon,authenticated,service_role;

CREATE OR REPLACE FUNCTION sniper.vertical_market_phase(
  p_mint text,p_since timestamptz,p_base numeric,p_multiple numeric,p_marks boolean
) RETURNS TABLE(spike boolean,reversal boolean,recovered boolean,orderly boolean,
                recovery_at timestamptz,orderly_at timestamptz,
                latest_price numeric,latest_at timestamptz,peak_price numeric,peak_at timestamptz)
LANGUAGE sql STABLE SET search_path TO '' AS $market$
  WITH raw AS (
    SELECT t.price_sol,t.event_at,t.id::bigint seq
      FROM sniper.token_trades t
     WHERE NOT p_marks AND t.mint=p_mint AND t.side IN ('buy','sell')
       AND t.price_sol>0 AND t.sol_amount>0 AND t.token_amount>0
       AND t.signature IS NOT NULL AND t.trader IS NOT NULL
       AND t.event_at BETWEEN greatest(p_since,pg_catalog.now()-interval '60 seconds') AND pg_catalog.now()
       AND t.received_at BETWEEN pg_catalog.now()-interval '65 seconds' AND pg_catalog.now()
       AND t.received_at-t.event_at BETWEEN interval '-2 seconds' AND interval '20 seconds'
    UNION ALL
    SELECT m.price_sol,m.observed_at,0::bigint
      FROM sniper.live_position_price_marks m
     WHERE p_marks AND m.mint=p_mint AND m.price_sol>0
       AND m.observed_at BETWEEN greatest(p_since,pg_catalog.now()-interval '60 seconds') AND pg_catalog.now()
  ), bucketed AS (
    SELECT DISTINCT ON (pg_catalog.date_bin(interval '250 milliseconds',event_at,'2000-01-01 UTC'::timestamptz))
           price_sol,event_at
      FROM raw
     ORDER BY pg_catalog.date_bin(interval '250 milliseconds',event_at,'2000-01-01 UTC'::timestamptz),event_at DESC,seq DESC
  ), tape AS (
    SELECT array_agg(price_sol ORDER BY event_at) prices,array_agg(event_at ORDER BY event_at) times FROM bucketed
  )
  SELECT ph.* FROM tape CROSS JOIN LATERAL sniper.vertical_price_phase(
    prices,times,pg_catalog.now(),p_base,p_multiple) ph;
$market$;
REVOKE ALL ON FUNCTION sniper.vertical_market_phase(text,timestamptz,numeric,numeric,boolean)
  FROM PUBLIC,anon,authenticated,service_role;

-- Require the same independent demand used by DEX when re-entering a
-- previously vertical token. At least two buyers; no single-wallet burst;
-- signed trades and the latest independent buy must be fresh.
CREATE OR REPLACE FUNCTION sniper.vertical_new_demand(p_mint text,p_since timestamptz)
RETURNS boolean LANGUAGE sql STABLE SET search_path TO '' AS $flow$
  WITH creator AS (
    SELECT (SELECT l.creator FROM sniper.launches l WHERE l.mint=p_mint LIMIT 1) id
  ), tape AS MATERIALIZED (
    SELECT t.side,t.trader,t.sol_amount,t.event_at
      FROM sniper.token_trades t CROSS JOIN creator c
     WHERE p_since IS NOT NULL AND t.mint=p_mint AND t.signature IS NOT NULL
       AND t.trader IS NOT NULL AND t.sol_amount>0 AND t.price_sol>0 AND t.token_amount>0
       AND t.event_at BETWEEN greatest(p_since,pg_catalog.now()-interval '12 seconds') AND pg_catalog.now()
       AND t.received_at BETWEEN pg_catalog.now()-interval '15 seconds' AND pg_catalog.now()
       AND t.received_at-t.event_at BETWEEN interval '-2 seconds' AND interval '10 seconds'
       AND (t.side='sell' OR (t.side='buy' AND t.trader IS DISTINCT FROM c.id))
  ), buyers AS (
    SELECT trader,sum(sol_amount) amount FROM tape WHERE side='buy' GROUP BY trader
  ), totals AS (
    SELECT coalesce(sum(sol_amount) FILTER(WHERE side='buy'),0) buys,
           coalesce(sum(sol_amount) FILTER(WHERE side='sell'),0) sells,
           count(DISTINCT trader) FILTER(WHERE side='buy' AND sol_amount>=0.001) buyer_count,
           max(event_at) FILTER(WHERE side='buy') last_buy FROM tape
  )
  SELECT coalesce(t.buyer_count>=2 AND t.buys>=greatest(0.01::numeric,1.25*t.sells)
    AND (SELECT max(amount) FROM buyers)<=0.70*t.buys
    AND t.last_buy>=pg_catalog.now()-interval '5 seconds',false) FROM totals t;
$flow$;
REVOKE ALL ON FUNCTION sniper.vertical_new_demand(text,timestamptz) FROM PUBLIC,anon,authenticated,service_role;

-- Confirmed post-entry vertical reversal: retain the existing +100% arming
-- threshold, but anchor it to the actual position entry rather than the first
-- delayed tick. Raw trades and marks are evaluated independently.
CREATE OR REPLACE FUNCTION sniper.vertical_position_reversal(p_mint text,p_opened timestamptz,p_entry numeric)
RETURNS boolean LANGUAGE sql STABLE SET search_path TO '' AS $exit$
  SELECT p_mint <> '6cCBF9gtyp3c6VmyxUWzETk3yFmxhjvPm15cxicfpump' AND (
    EXISTS(SELECT 1 FROM sniper.vertical_market_phase(p_mint,p_opened,nullif(p_entry,0),2.0,false) v WHERE v.reversal)
    OR EXISTS(SELECT 1 FROM sniper.vertical_market_phase(p_mint,p_opened,nullif(p_entry,0),2.0,true) v WHERE v.reversal)
  );
$exit$;
REVOKE ALL ON FUNCTION sniper.vertical_position_reversal(text,timestamptz,numeric) FROM PUBLIC,anon,authenticated,service_role;

CREATE OR REPLACE FUNCTION public.sniper_live_vertical_reversal_guard(p_mint text,p_source_details jsonb DEFAULT '{}'::jsonb)
RETURNS TABLE(action text,reason text) LANGUAGE sql SECURITY DEFINER SET search_path TO '' AS $guard$
  WITH phase AS MATERIALIZED (
    SELECT * FROM sniper.vertical_market_phase(p_mint,pg_catalog.now()-interval '60 seconds',NULL,4.0,false)
  ), input AS (
    SELECT CASE WHEN pg_catalog.pg_input_is_valid(p_source_details#>>'{_candidate_entry,price_sol}','numeric')
      THEN (p_source_details#>>'{_candidate_entry,price_sol}')::numeric END price,
      CASE WHEN pg_catalog.pg_input_is_valid(p_source_details#>>'{_candidate_entry,event_at}','timestamptz')
      THEN (p_source_details#>>'{_candidate_entry,event_at}')::timestamptz END event_at
  ), canonical_first AS MATERIALIZED (
    SELECT f.event_at,f.price_sol FROM sniper.first_launch_buys f
    WHERE f.mint=p_mint AND f.signature IS NOT NULL AND f.trader IS NOT NULL
      AND f.creator IS NOT NULL AND f.trader<>f.creator AND f.price_sol>0
      AND f.event_at<=pg_catalog.now()
  ), recent_first AS (
    SELECT t.event_at,t.price_sol FROM sniper.token_trades t JOIN sniper.launches l ON l.mint=t.mint
    WHERE t.mint=p_mint AND t.side='buy' AND t.signature IS NOT NULL AND t.trader IS NOT NULL
      AND l.creator IS NOT NULL AND t.trader<>l.creator AND t.price_sol>0
      AND t.event_at BETWEEN pg_catalog.now()-interval '60 seconds' AND pg_catalog.now()
      AND NOT EXISTS(SELECT 1 FROM canonical_first)
    ORDER BY t.event_at,t.id LIMIT 1
  ), first_verified AS (
    SELECT f.event_at,f.price_sol FROM canonical_first f UNION ALL
    SELECT t.event_at,t.price_sol FROM recent_first t
  ), first_risk AS (
    SELECT coalesce(f.price_sol>0 AND greatest(
      CASE WHEN ph.peak_at>=f.event_at THEN ph.peak_price END,
      CASE WHEN ph.latest_at>=greatest(f.event_at,pg_catalog.now()-interval '10 seconds') THEN ph.latest_price END,
      CASE WHEN i.event_at BETWEEN greatest(f.event_at,pg_catalog.now()-interval '60 seconds') AND pg_catalog.now()+interval '5 seconds' THEN i.price END
    )>=f.price_sol*4.0,false) flagged,
      coalesce(f.event_at>=pg_catalog.now()-interval '60 seconds',false) recent
    FROM phase ph CROSS JOIN input i LEFT JOIN first_verified f ON true
  ), decision AS (
    SELECT ph.*,fr.flagged first_flag,fr.recent first_recent,
      (ph.spike OR (fr.flagged AND fr.recent)) rapid,
      i.event_at IS NOT NULL explicit_candidate
    FROM phase ph CROSS JOIN first_risk fr CROSS JOIN input i
  ), proof AS (
    SELECT d.*,
      CASE WHEN d.reversal THEN false
        WHEN d.rapid THEN d.recovered AND sniper.vertical_new_demand(p_mint,d.recovery_at)
        WHEN d.first_flag THEN
          (d.recovered AND sniper.vertical_new_demand(p_mint,d.recovery_at)) OR
          (d.orderly AND sniper.vertical_new_demand(p_mint,d.orderly_at))
        ELSE true END entry_ok,
      CASE WHEN NOT d.explicit_candidate THEN EXISTS(SELECT 1 FROM sniper.positions p
        WHERE p.mint=p_mint AND p.status='open' AND p.quantity>0
          AND sniper.vertical_position_reversal(p.mint,p.opened_at,p.entry_price)) ELSE false END exit_now
    FROM decision d
  )
  SELECT CASE WHEN p.exit_now THEN 'emergency_exit' WHEN NOT p.entry_ok THEN 'defer_buy' ELSE 'allow' END,
         CASE WHEN p.exit_now THEN 'post_spike_confirmed_reversal'
           WHEN NOT p.entry_ok AND p.reversal THEN 'active_post_spike_reversal'
           WHEN NOT p.entry_ok AND p.rapid THEN 'rapid_300pct_growth_waiting_for_new_demand'
           WHEN NOT p.entry_ok THEN 'historical_runup_missing_fresh_base_confirmation'
           WHEN p.rapid OR p.first_flag THEN 'fresh_base_and_independent_demand_confirmed'
           ELSE 'no_confirmed_vertical_exhaustion' END
    FROM proof p WHERE p_mint IS NOT NULL AND p_mint<>''
      AND p_mint<>'6cCBF9gtyp3c6VmyxUWzETk3yFmxhjvPm15cxicfpump';
$guard$;
REVOKE ALL ON FUNCTION public.sniper_live_vertical_reversal_guard(text,jsonb) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_vertical_reversal_guard(text,jsonb) TO service_role;

-- Legacy one-argument callers and the existing INSERT trigger use the same
-- decision, including when no candidate JSON was supplied. An empty JSON must
-- not silently bypass the live tape check.
CREATE OR REPLACE FUNCTION public.sniper_live_vertical_reversal_guard(p_mint text)
RETURNS TABLE(action text,reason text) LANGUAGE sql SECURITY DEFINER SET search_path TO '' AS $legacy$
  SELECT g.action,g.reason FROM public.sniper_live_vertical_reversal_guard(p_mint,'{}'::jsonb) g;
$legacy$;
REVOKE ALL ON FUNCTION public.sniper_live_vertical_reversal_guard(text) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_vertical_reversal_guard(text) TO service_role;


-- Detailed overload keeps the previous broad/mark flash-dump rules unchanged.
-- Scope vertical risk to the actual position, including Jupiter. The legacy
-- no-argument RPC remains supported for rolling deployment.
CREATE OR REPLACE FUNCTION public.sniper_live_flash_dump_mints(p_details boolean)
RETURNS TABLE(mint text,position_id uuid,reason text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $risks$
  WITH risks AS MATERIALIZED (
    SELECT p.mint,p.id AS position_id,
      CASE WHEN sniper.vertical_position_reversal(p.mint,p.opened_at,p.entry_price)
        THEN 'vertical_reversal'
        WHEN EXISTS (
         SELECT 1
           FROM (
             SELECT coalesce(sum(t.sol_amount) FILTER (WHERE t.side='sell'),0) sell_sol,
                    coalesce(sum(t.sol_amount) FILTER (WHERE t.side='buy'),0) buy_sol
               FROM sniper.token_trades t
              WHERE t.mint=p.mint
                AND t.event_at>=greatest(coalesce(p.opened_at,pg_catalog.now()-interval '15 seconds'),pg_catalog.now()-interval '15 seconds')
                AND t.event_at<=pg_catalog.now()
                AND t.received_at>=pg_catalog.now()-interval '20 seconds'
           ) flow
          WHERE flow.sell_sol>=10.0 AND flow.sell_sol>flow.buy_sol
       )
        OR EXISTS (
         SELECT 1
           FROM LATERAL (
             SELECT m.price_sol
               FROM (
                 SELECT m.price_sol,m.observed_at FROM sniper.paper_price_marks m
                  WHERE m.mint=p.mint AND m.price_sol>0
                    AND m.observed_at>=greatest(coalesce(p.opened_at,pg_catalog.now()-interval '15 seconds'),pg_catalog.now()-interval '15 seconds')
                    AND m.observed_at<=pg_catalog.now()
                 UNION ALL
                 SELECT lm.price_sol,lm.observed_at FROM sniper.live_position_price_marks lm
                  WHERE lm.mint=p.mint AND lm.price_sol>0
                    AND lm.observed_at>=greatest(coalesce(p.opened_at,pg_catalog.now()-interval '15 seconds'),pg_catalog.now()-interval '15 seconds')
                    AND lm.observed_at<=pg_catalog.now()
               ) m
              ORDER BY m.observed_at DESC LIMIT 1
           ) current_mark
          WHERE current_mark.price_sol <= (
            SELECT max(m.price_sol)*0.90
              FROM (
                SELECT m.price_sol,m.observed_at FROM sniper.paper_price_marks m
                 WHERE m.mint=p.mint AND m.price_sol>0
                   AND m.observed_at>=greatest(coalesce(p.opened_at,pg_catalog.now()-interval '15 seconds'),pg_catalog.now()-interval '15 seconds')
                   AND m.observed_at<=pg_catalog.now()
                UNION ALL
                SELECT lm.price_sol,lm.observed_at FROM sniper.live_position_price_marks lm
                 WHERE lm.mint=p.mint AND lm.price_sol>0
                   AND lm.observed_at>=greatest(coalesce(p.opened_at,pg_catalog.now()-interval '15 seconds'),pg_catalog.now()-interval '15 seconds')
                   AND lm.observed_at<=pg_catalog.now()
              ) m
          )
       )
        THEN 'flash_dump' END AS reason
    FROM sniper.positions p
    WHERE p.status='open' AND p.quantity>0 AND p_details IS TRUE
  )
  SELECT r.mint,r.position_id,r.reason FROM risks r WHERE r.reason IS NOT NULL;
$risks$;
REVOKE ALL ON FUNCTION public.sniper_live_flash_dump_mints(boolean) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_flash_dump_mints(boolean) TO service_role;

CREATE OR REPLACE FUNCTION public.sniper_live_flash_dump_mints()
RETURNS TABLE(mint text) LANGUAGE sql SECURITY DEFINER SET search_path TO '' AS $legacy$
  SELECT DISTINCT r.mint FROM public.sniper_live_flash_dump_mints(true) r;
$legacy$;
REVOKE ALL ON FUNCTION public.sniper_live_flash_dump_mints() FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_flash_dump_mints() TO service_role;

CREATE OR REPLACE FUNCTION public.sniper_live_order_set_exit_reason(p_order_id uuid, p_exit_reason text)
 RETURNS boolean
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE
  v_updated integer;
BEGIN
  IF p_order_id IS NULL OR p_exit_reason IS NULL OR p_exit_reason NOT IN (
    'stop','take_profit','profit_lock','take_profit_stage_1','take_profit_stage_2',
    'trailing_profit_exit','flash_dump','vertical_reversal','stagnant','stagnant_negative_flow','dex_stagnant',
    'expired_unknown_sell_recovery','manual','parked_recovery','unspecified'
  ) THEN
    RETURN false;
  END IF;

  UPDATE sniper.live_orders
     SET exit_reason = p_exit_reason
   WHERE id = p_order_id
     AND side = 'sell'
     AND status = 'prepared'
     AND (exit_reason IS NULL OR exit_reason = p_exit_reason);

  GET DIAGNOSTICS v_updated = ROW_COUNT;
  RETURN v_updated = 1;
END;
$function$
;


-- Behavioral verification, in the same atomic transaction. Synthetic data
-- never touches financial history, positions, orders or trade tables.
DO $smoke$
DECLARE
  ts timestamptz := pg_catalog.now();
  times6 timestamptz[];
  times7 timestamptz[];
  result record;
BEGIN
  times6:=ARRAY[ts-interval '5 seconds',ts-interval '4 seconds',
    ts-interval '3 seconds',ts-interval '2 seconds',ts-interval '1 second',ts];
  times7:=ARRAY[ts-interval '6 seconds']||times6;
  SELECT * INTO result FROM sniper.vertical_price_phase(ARRAY[1,2,4,4.01,4.02,4.03]::numeric[],times6,ts,NULL,4);
  IF NOT result.spike OR result.reversal THEN RAISE EXCEPTION 'vertical_rise_not_reversal'; END IF;
  SELECT * INTO result FROM sniper.vertical_price_phase(ARRAY[1,2,4,3.8,3.7,3.5]::numeric[],times6,ts,NULL,4);
  IF NOT result.spike OR NOT result.reversal THEN RAISE EXCEPTION 'vertical_real_reversal_missing'; END IF;
  SELECT * INTO result FROM sniper.vertical_price_phase(ARRAY[1,4,3.7,3.6,3.5,4.2,4.1]::numeric[],times7,ts,NULL,4);
  IF result.reversal THEN RAISE EXCEPTION 'vertical_prepeak_downs_must_not_count'; END IF;
  SELECT * INTO result FROM sniper.vertical_price_phase(ARRAY[1,4,3.5,3,3.05,3.1,3.2]::numeric[],times7,ts,NULL,4);
  IF NOT result.recovered OR result.reversal THEN RAISE EXCEPTION 'vertical_new_base_not_recognized'; END IF;
  SELECT * INTO result FROM sniper.vertical_price_phase(ARRAY[2,2.2,2.4,2.2,2.1,2.0]::numeric[],times6,ts,1,2);
  IF NOT result.spike OR NOT result.reversal THEN RAISE EXCEPTION 'vertical_exit_entry_anchor_missing'; END IF;
  SELECT * INTO result FROM sniper.vertical_price_phase(ARRAY[1,2,4,3.8,3.7,3.5]::numeric[],times6,ts+interval '20 seconds',NULL,4);
  IF result.reversal OR result.recovered THEN RAISE EXCEPTION 'vertical_stale_tape_must_not_signal'; END IF;
  SELECT * INTO result FROM sniper.vertical_price_phase(ARRAY[1,1.01,1.02,1.025,1.03,1.04]::numeric[],times6,ts,NULL,4);
  IF result.spike OR result.reversal OR NOT result.orderly THEN RAISE EXCEPTION 'vertical_orderly_demand_context'; END IF;
  PERFORM * FROM public.sniper_live_vertical_reversal_guard('vertical-smoke-nonexistent','{"signal":{"metrics":{"price_change_5m_pct":400},"observed_at":"invalid"}}'::jsonb);
  PERFORM count(*) FROM public.sniper_live_flash_dump_mints(true);
END;
$smoke$;
NOTIFY pgrst,'reload schema';
COMMIT;

