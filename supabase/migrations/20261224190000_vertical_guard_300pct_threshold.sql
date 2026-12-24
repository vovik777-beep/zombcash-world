-- Raise the late-entry exclusion threshold from +100% to +300%.
-- Keep the tape-based open-position reversal guard aligned with a 4x impulse.
BEGIN;
SET LOCAL lock_timeout='3s';

CREATE OR REPLACE FUNCTION public.sniper_live_vertical_reversal_guard(
  p_mint text,
  p_source_details jsonb DEFAULT '{}'::jsonb
)
RETURNS TABLE(action text, reason text)
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $function$
  WITH source_nodes AS (
    SELECT value AS node
      FROM jsonb_path_query(
        coalesce(p_source_details,'{}'::jsonb),
        '$.** ? (@.metrics.price_change_5m_pct >= 300)'
      ) AS q(value)
  ), source_spike AS (
    SELECT EXISTS (
      SELECT 1 FROM source_nodes n
       WHERE coalesce(
         nullif(n.node->>'observed_at','')::timestamptz,
         nullif(n.node->>'source_message_at','')::timestamptz,
         nullif(n.node->>'timestamp','')::timestamptz
       ) >= pg_catalog.now()-interval '30 minutes'
    ) AS triggered
  ), tape_raw AS (
    SELECT t.price_sol, t.event_at, t.received_at, t.id::bigint AS seq
      FROM sniper.token_trades t
     WHERE t.mint=p_mint AND t.side IN ('buy','sell') AND t.price_sol>0
       AND t.event_at>=greatest(
         coalesce((SELECT max(p.opened_at) FROM sniper.positions p
                    WHERE p.mint=p_mint AND p.status='open' AND p.quantity>0),
                  pg_catalog.now()-interval '60 seconds'),
         pg_catalog.now()-interval '60 seconds')
       AND t.event_at<=pg_catalog.now()
    UNION ALL
    SELECT m.price_sol,m.observed_at,m.observed_at,
           (extract(epoch FROM m.observed_at)*1000000)::bigint
      FROM sniper.live_position_price_marks m
     WHERE m.mint=p_mint
       AND m.observed_at>=greatest(
         coalesce((SELECT max(p.opened_at) FROM sniper.positions p
                    WHERE p.mint=p_mint AND p.status='open' AND p.quantity>0),
                  pg_catalog.now()-interval '60 seconds'),
         pg_catalog.now()-interval '60 seconds')
       AND m.observed_at<=pg_catalog.now()
  ), tape AS (
    SELECT price_sol,event_at,received_at,
           row_number() OVER (ORDER BY event_at DESC,seq DESC) AS rn,
           lag(price_sol) OVER (ORDER BY event_at DESC,seq DESC) AS previous_price,
           lag(event_at) OVER (ORDER BY event_at DESC,seq DESC) AS previous_at
      FROM tape_raw
  ), stats AS (
    SELECT (array_agg(price_sol ORDER BY event_at ASC,rn DESC))[1] AS first_price,
           max(price_sol) AS peak_price,count(*) AS ticks
      FROM tape
  ), reversal AS (
    SELECT count(*) FILTER (WHERE price_sol<previous_price) AS down_ticks
      FROM tape WHERE rn<=6 AND previous_price IS NOT NULL
  ), grind AS (
    SELECT avg(((price_sol/previous_price)-1.0) /
               greatest(extract(epoch FROM (event_at-previous_at)),0.05))
             FILTER (WHERE rn BETWEEN 5 AND 12 AND previous_price>0) AS prior_slope,
           avg(((price_sol/previous_price)-1.0) /
               greatest(extract(epoch FROM (event_at-previous_at)),0.05))
             FILTER (WHERE rn BETWEEN 1 AND 4 AND previous_price>0) AS recent_slope,
           count(*) FILTER (WHERE rn<=4 AND price_sol<=previous_price) AS recent_non_rising,
           min(event_at) FILTER (WHERE rn<=4) AS recent_start,
           max(event_at) FILTER (WHERE rn<=1) AS recent_end
      FROM tape
  ), tape_risk AS (
    SELECT (s.first_price>0 AND s.peak_price>=s.first_price*4.0 AND
            (r.down_ticks>=3 OR
             (g.prior_slope>0 AND g.recent_slope<=g.prior_slope*0.25
              AND g.recent_non_rising>=2
              AND g.recent_end-g.recent_start>=interval '3 seconds'))
            AND EXISTS (SELECT 1 FROM tape x WHERE x.rn=1
                        AND x.received_at>=pg_catalog.now()-interval '10 seconds')) AS triggered
      FROM stats s CROSS JOIN reversal r CROSS JOIN grind g
  ), open_lot AS (
    SELECT EXISTS (SELECT 1 FROM sniper.positions p
                    WHERE p.mint=p_mint AND p.status='open' AND p.quantity>0) AS has_open
  ), decision AS (
    SELECT source_spike.triggered AS source_triggered,
           coalesce(tape_risk.triggered,false) AS tape_triggered,
           open_lot.has_open
      FROM source_spike CROSS JOIN tape_risk CROSS JOIN open_lot
  )
  SELECT CASE
           WHEN decision.has_open AND decision.tape_triggered THEN 'emergency_exit'
           WHEN NOT decision.has_open AND decision.source_triggered THEN 'defer_buy'
           WHEN NOT decision.has_open AND decision.tape_triggered THEN 'defer_buy'
           ELSE 'allow' END,
         CASE
           WHEN decision.has_open AND decision.tape_triggered THEN 'post_spike_momentum_fade'
           WHEN NOT decision.has_open AND decision.source_triggered THEN 'recent_source_reported_100pct_plus_5m_runup'
           WHEN NOT decision.has_open AND decision.tape_triggered THEN 'pre_entry_vertical_reversal'
           ELSE 'no_confirmed_vertical_exhaustion' END
    FROM decision
   WHERE p_mint IS NOT NULL AND p_mint <> ''
     AND p_mint <> '6cCBF9gtyp3c6VmyxUWzETk3yFmxhjvPm15cxicfpump';
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_vertical_reversal_guard(text,jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_vertical_reversal_guard(text,jsonb) TO service_role;
COMMIT;
