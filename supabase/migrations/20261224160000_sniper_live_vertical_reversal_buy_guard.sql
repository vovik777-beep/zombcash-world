-- Shared pre-trade guard for post-parabolic reversal risk.
-- Candidate BUYs are deferred; open positions signal the existing Live Exit Worker.
BEGIN;
SET LOCAL lock_timeout='3s';
CREATE OR REPLACE FUNCTION public.sniper_live_vertical_reversal_guard(p_mint text)
RETURNS TABLE(action text, reason text)
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $function$
  WITH tape AS (
    SELECT t.price_sol, t.event_at, t.received_at, t.id,
           row_number() OVER (ORDER BY t.event_at DESC,t.id DESC) AS rn,
           lag(t.price_sol) OVER (ORDER BY t.event_at DESC,t.id DESC) AS previous_price,
           lag(t.event_at) OVER (ORDER BY t.event_at DESC,t.id DESC) AS previous_at
      FROM sniper.token_trades t
     WHERE t.mint=p_mint AND t.side IN ('buy','sell') AND t.price_sol>0
       AND t.event_at>=greatest(
         coalesce((SELECT max(p.opened_at) FROM sniper.positions p
                    WHERE p.mint=p_mint AND p.status='open' AND p.quantity>0),
                  pg_catalog.now()-interval '60 seconds'),
         pg_catalog.now()-interval '60 seconds')
       AND t.event_at<=pg_catalog.now()
  ), stats AS (
    SELECT (array_agg(price_sol ORDER BY event_at ASC,id ASC))[1] AS first_price,
           max(price_sol) AS peak_price,
           count(*) AS ticks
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
  ), risk AS (
    SELECT (s.first_price>0 AND s.peak_price>=s.first_price*2.0 AND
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
  )
  SELECT CASE WHEN risk.triggered AND open_lot.has_open THEN 'emergency_exit'
              WHEN risk.triggered THEN 'defer_buy' ELSE 'allow' END,
         CASE WHEN risk.triggered THEN 'vertical_reversal_after_100pct_runup'
              ELSE 'no_vertical_reversal' END
    FROM risk CROSS JOIN open_lot
   WHERE p_mint IS NOT NULL AND p_mint <> ''
     AND p_mint <> '6cCBF9gtyp3c6VmyxUWzETk3yFmxhjvPm15cxicfpump';
$function$;
REVOKE ALL ON FUNCTION public.sniper_live_vertical_reversal_guard(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.sniper_live_vertical_reversal_guard(text) TO service_role;
COMMIT;
