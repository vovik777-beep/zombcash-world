-- Relax vertical-reversal detection to catch repeated lower ticks even when
-- small BUY ticks are interleaved, and remove the percentage pullback gate.
BEGIN;
SET LOCAL lock_timeout='3s';

DO $migration$
DECLARE
  v_definition text;
  v_old text := $old$
       -- Vertical-move reversal guard: after a >=100% rise from the first
       -- post-entry mark within 60 seconds, exit on three consecutive lower
       -- ticks and at least a 0.25% retrace from the observed peak. The raw trade tape
       -- is read newest-first so p1/p2/p3 are the three preceding prices.
       EXISTS (
         WITH mark_tape AS (
           SELECT m.price_sol, m.event_at, m.received_at, m.id,
                  row_number() OVER (ORDER BY m.event_at DESC,m.id DESC) AS rn,
                  lag(m.price_sol,1) OVER (ORDER BY m.event_at DESC,m.id DESC) AS p1,
                  lag(m.price_sol,2) OVER (ORDER BY m.event_at DESC,m.id DESC) AS p2,
                  lag(m.price_sol,3) OVER (ORDER BY m.event_at DESC,m.id DESC) AS p3
             FROM sniper.token_trades m
            WHERE m.mint=p.mint AND m.side IN ('buy','sell') AND m.price_sol>0
              AND m.event_at>=greatest(coalesce(p.opened_at,pg_catalog.now()-interval '60 seconds'),pg_catalog.now()-interval '60 seconds')
              AND m.event_at<=pg_catalog.now()
         ),
         mark_stats AS (
           SELECT (array_agg(m.price_sol ORDER BY m.event_at ASC,m.id ASC))[1] AS first_price,
                  max(m.price_sol) AS peak_price
             FROM mark_tape m
         )
         SELECT 1
           FROM mark_tape latest
           CROSS JOIN mark_stats stats
          WHERE latest.rn=1
            AND latest.received_at>=pg_catalog.now()-interval '10 seconds'
            AND latest.p3 IS NOT NULL
            AND latest.price_sol<latest.p1
            AND latest.p1<latest.p2
            AND latest.p2<latest.p3
            AND stats.first_price>0
            AND stats.peak_price>=stats.first_price*2.0
            AND latest.price_sol<=stats.peak_price*0.9975
       )
$old$;
  v_new text := $new$
       -- Vertical-move reversal guard: after a >=100% rise from the first
       -- post-entry price within 60 seconds, exit when downward price ticks
       -- repeatedly appear among the latest six price changes. Small BUY
       -- ticks may be interleaved; three or more lower ticks are sufficient.
       -- No minimum pullback from the peak is required. A gentle post-spike grind
       -- is also watched: six small upticks in the prior nine transitions followed
       -- by at least two non-rising newest transitions signal fading momentum.
       EXISTS (
         WITH mark_tape AS (
           SELECT m.price_sol, m.event_at, m.received_at, m.id,
                  row_number() OVER (ORDER BY m.event_at DESC,m.id DESC) AS rn,
                  lag(m.price_sol,1) OVER (ORDER BY m.event_at DESC,m.id DESC) AS previous_price
             FROM sniper.token_trades m
            WHERE m.mint=p.mint AND m.side IN ('buy','sell') AND m.price_sol>0
              AND m.event_at>=greatest(coalesce(p.opened_at,pg_catalog.now()-interval '60 seconds'),pg_catalog.now()-interval '60 seconds')
              AND m.event_at<=pg_catalog.now()
         ),
         mark_stats AS (
           SELECT (array_agg(m.price_sol ORDER BY m.event_at ASC,m.id ASC))[1] AS first_price,
                  max(m.price_sol) AS peak_price
             FROM mark_tape m
         ),
         recent_reversals AS (
           SELECT count(*) FILTER (WHERE t.price_sol<t.previous_price) AS down_ticks
             FROM mark_tape t
            WHERE t.rn<=6 AND t.previous_price IS NOT NULL
         ),
         grind_context AS (
           -- A slow, orderly climb after the explosive leg: older ticks trend
           -- upward in small increments, then the newest ticks lose that slope.
           SELECT count(*) FILTER (
                    WHERE t.price_sol>t.previous_price
                      AND (t.price_sol/t.previous_price-1.0)<=0.015
                  ) AS gentle_up_ticks
             FROM mark_tape t
            WHERE t.rn BETWEEN 4 AND 12 AND t.previous_price IS NOT NULL
         ),
         grind_fade AS (
           SELECT count(*) FILTER (WHERE t.price_sol<=t.previous_price) AS fading_ticks
             FROM mark_tape t
            WHERE t.rn<=3 AND t.previous_price IS NOT NULL
         )
         SELECT 1
           FROM mark_tape latest
           CROSS JOIN mark_stats stats
           CROSS JOIN recent_reversals reversals
           CROSS JOIN grind_context grind
           CROSS JOIN grind_fade fade
          WHERE latest.rn=1
            AND p.mint <> '6cCBF9gtyp3c6VmyxUWzETk3yFmxhjvPm15cxicfpump'
            AND latest.received_at>=pg_catalog.now()-interval '10 seconds'
            AND stats.first_price>0
            AND stats.peak_price>=stats.first_price*2.0
            AND (
              reversals.down_ticks>=3
              OR (grind.gentle_up_ticks>=6 AND fade.fading_ticks>=2)
            )
       )
$new$;
BEGIN
  v_definition := pg_catalog.pg_get_functiondef('public.sniper_live_flash_dump_mints()'::regprocedure);

  IF pg_catalog.strpos(v_definition,v_old)=0
     OR pg_catalog.strpos(v_definition,v_old)>0 AND
        pg_catalog.strpos(pg_catalog.substr(v_definition,pg_catalog.strpos(v_definition,v_old)+pg_catalog.length(v_old)),v_old)>0 THEN
    RAISE EXCEPTION 'Existing vertical reversal block missing or ambiguous; refusing rewrite';
  END IF;
  IF pg_catalog.strpos(v_definition,'WHERE flow.sell_sol>=10.0')=0
     OR pg_catalog.strpos(v_definition,'max(m.price_sol)*0.90')=0 THEN
    RAISE EXCEPTION 'Existing Flash Dump protections are not present; refusing to rewrite';
  END IF;

  v_definition := pg_catalog.replace(v_definition,v_old,v_new);

  IF pg_catalog.strpos(v_definition,'reversals.down_ticks>=3')=0
     OR pg_catalog.strpos(v_definition,'t.rn<=6')=0
     OR pg_catalog.strpos(v_definition,'stats.peak_price>=stats.first_price*2.0')=0
     OR pg_catalog.strpos(v_definition,'p.mint <> ''6cCBF9gtyp3c6VmyxUWzETk3yFmxhjvPm15cxicfpump''')=0
     OR pg_catalog.strpos(v_definition,'latest.price_sol<=stats.peak_price*0.9975')>0
     OR pg_catalog.strpos(v_definition,'WHERE flow.sell_sol>=10.0')=0
     OR pg_catalog.strpos(v_definition,'max(m.price_sol)*0.90')=0 THEN
    RAISE EXCEPTION 'Updated vertical reversal protection validation failed';
  END IF;

  EXECUTE v_definition;
END;
$migration$;

COMMIT;
