-- Complete late-entry protection with GMGN 1h momentum and an independent first-BUY price anchor.
-- Keep the existing 5m +300% threshold and 4x post-entry tape reversal logic.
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
        '$.** ? (@.metrics.price_change_5m_pct >= 300 || @.metrics.price_change_1h_pct >= 300)'
      ) AS q(value)
  ), source_spike AS (
    SELECT EXISTS (
      SELECT 1 FROM source_nodes n
       WHERE coalesce(
         nullif(n.node->>'observed_at','')::timestamptz,
         nullif(n.node->>'source_message_at','')::timestamptz,
         nullif(n.node->>'timestamp','')::timestamptz
       ) BETWEEN pg_catalog.now()-interval '30 minutes'
         AND pg_catalog.now()+interval '5 seconds'
    ) AS triggered
  ), candidate_entry_input AS (
    SELECT
      CASE WHEN pg_catalog.pg_input_is_valid(
        p_source_details #>> '{_candidate_entry,price_sol}', 'numeric'
      ) THEN (p_source_details #>> '{_candidate_entry,price_sol}')::numeric END AS price_sol,
      CASE WHEN pg_catalog.pg_input_is_valid(
        p_source_details #>> '{_candidate_entry,event_at}', 'timestamptz'
      ) THEN (p_source_details #>> '{_candidate_entry,event_at}')::timestamptz END AS event_at
  ), candidate_entry AS (
    -- Boost/Listing candidates may not carry an execution price. If a recent
    -- BUY trade exists before the discovery observation, use its price as the
    -- candidate-side anchor; otherwise the source-metric gate remains active.
    SELECT coalesce(i.price_sol, (
      SELECT t.price_sol
        FROM sniper.token_trades t
       WHERE t.mint=p_mint AND t.side='buy' AND t.signature IS NOT NULL AND t.price_sol>0
         AND i.event_at IS NOT NULL
         AND t.event_at<=i.event_at
         AND t.event_at>=i.event_at-interval '180 seconds'
       ORDER BY t.event_at DESC,t.id DESC
       LIMIT 1
    )) AS price_sol,
    i.event_at
    FROM candidate_entry_input i
  ), launch_creator AS (
    SELECT l.creator
      FROM sniper.launches l
     WHERE l.mint=p_mint AND l.creator IS NOT NULL
     ORDER BY l.event_at ASC
     LIMIT 1
  ), first_buy_candidates AS (
    -- Prefer the dedicated first-launch capture when available; the trade tape
    -- supplies the same earliest independent BUY baseline for other entry lanes.
    SELECT f.event_at,f.price_sol
      FROM sniper.first_launch_buys f
     WHERE f.mint=p_mint
       AND f.event_at>=pg_catalog.now()-interval '3 hours'
       AND f.signature IS NOT NULL
       AND f.trader IS NOT NULL AND f.creator IS NOT NULL
       AND f.trader<>f.creator AND f.price_sol>0
    UNION ALL
    SELECT t.event_at,t.price_sol
      FROM sniper.token_trades t
      CROSS JOIN launch_creator lc
     WHERE t.mint=p_mint AND t.side='buy'
       AND t.event_at>=pg_catalog.now()-interval '3 hours'
       AND t.event_at<=pg_catalog.now()
       AND t.signature IS NOT NULL
       AND t.trader IS NOT NULL AND t.trader<>lc.creator
       AND t.price_sol>0
  ), first_buy AS (
    SELECT b.event_at,b.price_sol
      FROM first_buy_candidates b
     ORDER BY b.event_at ASC
     LIMIT 1
  ), entry_spike AS (
    SELECT EXISTS (
      SELECT 1
        FROM first_buy f
        CROSS JOIN candidate_entry c
       WHERE f.event_at>=pg_catalog.now()-interval '3 hours'
         AND f.event_at<=c.event_at
         AND c.event_at>=pg_catalog.now()-interval '180 seconds'
         AND c.event_at<=pg_catalog.now()+interval '5 seconds'
         AND f.price_sol>0
         AND c.price_sol>=f.price_sol*4.0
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
           entry_spike.triggered AS entry_triggered,
           coalesce(tape_risk.triggered,false) AS tape_triggered,
           candidate_entry.event_at IS NOT NULL AS has_candidate,
           open_lot.has_open
      FROM source_spike CROSS JOIN entry_spike CROSS JOIN candidate_entry
           CROSS JOIN tape_risk CROSS JOIN open_lot
  )
  SELECT CASE
           WHEN decision.has_candidate
             AND (decision.source_triggered OR decision.entry_triggered OR decision.tape_triggered)
             THEN 'defer_buy'
           WHEN decision.has_open AND decision.tape_triggered THEN 'emergency_exit'
           ELSE 'allow' END,
         CASE
           WHEN decision.has_candidate AND decision.source_triggered THEN 'recent_source_reported_300pct_plus_5m_or_1h_runup'
           WHEN decision.has_candidate AND decision.entry_triggered THEN 'entry_price_4x_from_first_independent_buy'
           WHEN decision.has_candidate AND decision.tape_triggered THEN 'pre_entry_vertical_reversal'
           WHEN decision.has_open AND decision.tape_triggered THEN 'post_spike_momentum_fade'
           ELSE 'no_confirmed_vertical_exhaustion' END
    FROM decision
   WHERE p_mint IS NOT NULL AND p_mint <> ''
     AND p_mint <> '6cCBF9gtyp3c6VmyxUWzETk3yFmxhjvPm15cxicfpump';
$function$;

-- Backfill the currently retained GMGN events from their original message text.
-- This makes the late-entry filter effective immediately after migration, not
-- only after the next Telegram alert arrives.
WITH parsed AS (
  SELECT e.id,
         regexp_match(
           e.raw_text,
           '5m\s*\|\s*1h\s*\|\s*6h\s*:\s*([+-]?[0-9]+(?:\.[0-9]+)?)\s*%\s*\|\s*([+-]?[0-9]+(?:\.[0-9]+)?)\s*%\s*\|\s*([+-]?[0-9]+(?:\.[0-9]+)?)\s*%',
           'i'
         ) AS windows
    FROM public.sniper_gmgn_signal_events e
   WHERE e.received_at>=pg_catalog.now()-interval '3 hours'
     AND e.raw_text ~* '5m\s*\|\s*1h\s*\|\s*6h\s*:'
), enriched AS (
  SELECT id,
         jsonb_build_object(
           'price_change_5m_pct', windows[1]::numeric,
           'price_change_1h_pct', windows[2]::numeric,
           'price_change_6h_pct', windows[3]::numeric
         ) AS metrics
    FROM parsed
   WHERE windows IS NOT NULL
)
UPDATE public.sniper_gmgn_signal_events e
   SET metrics=coalesce(e.metrics,'{}'::jsonb) || enriched.metrics
  FROM enriched
 WHERE e.id=enriched.id;

-- Propagate those exact event metrics into already materialized discovery rows.
-- Match event_id so an older Telegram observation is never paired with newer metrics.
WITH recent_events AS (
  SELECT e.id,e.mint,e.metrics
    FROM public.sniper_gmgn_signal_events e
   WHERE e.received_at>=pg_catalog.now()-interval '3 hours'
     AND e.metrics ? 'price_change_1h_pct'
), expanded AS (
  SELECT d.mint,k.key,k.value,e.metrics
    FROM public.sniper_discovery_candidates d
    CROSS JOIN LATERAL jsonb_each(
      CASE WHEN jsonb_typeof(d.source_details)='object'
           THEN d.source_details ELSE '{}'::jsonb END
    ) AS k(key,value)
    LEFT JOIN recent_events e
      ON e.mint=d.mint
     AND (k.key='telegram:gmgn' OR left(k.key,5)='gmgn_')
     AND k.value->>'event_id'=e.id::text
   WHERE d.last_seen_at>=pg_catalog.now()-interval '3 hours'
), rebuilt AS (
  SELECT mint,
         jsonb_object_agg(key,
           CASE WHEN metrics IS NOT NULL
             THEN jsonb_set(
               value,
               '{metrics}',
               coalesce(value->'metrics','{}'::jsonb) ||
                 jsonb_build_object(
                   'price_change_5m_pct',metrics->'price_change_5m_pct',
                   'price_change_1h_pct',metrics->'price_change_1h_pct',
                   'price_change_6h_pct',metrics->'price_change_6h_pct'
                 ),
               true
             )
             ELSE value
           END
         ) AS source_details
    FROM expanded
   GROUP BY mint
)
UPDATE public.sniper_discovery_candidates d
   SET source_details=rebuilt.source_details
  FROM rebuilt
 WHERE d.mint=rebuilt.mint
   AND d.source_details IS DISTINCT FROM rebuilt.source_details;

REVOKE ALL ON FUNCTION public.sniper_live_vertical_reversal_guard(text,jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_vertical_reversal_guard(text,jsonb) TO service_role;
COMMIT;
