-- Exit an open Live position early after a confirmed parabolic rise followed by
-- three consecutive lower price marks. This is intentionally independent of
-- sell-volume thresholds: small, persistent down-ticks after a 100% run-up
-- are an early reversal warning and must not wait for a large dump.
BEGIN;
SET LOCAL lock_timeout='3s';

DO $migration$
DECLARE
  v_definition text;
  v_needle text := '       -- Existing fast mark-based drawdown guard, anchored after entry.';
  v_insert text := $insert$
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
       OR
$insert$;
BEGIN
  v_definition := pg_catalog.pg_get_functiondef('public.sniper_live_flash_dump_mints()'::regprocedure);

  IF pg_catalog.strpos(v_definition,v_needle)=0
     OR pg_catalog.strpos(pg_catalog.substr(v_definition,pg_catalog.strpos(v_definition,v_needle)+pg_catalog.length(v_needle)),v_needle)>0 THEN
    RAISE EXCEPTION 'Live Flash Dump function shape changed or insertion point is ambiguous';
  END IF;
  IF pg_catalog.strpos(v_definition,'WHERE flow.sell_sol>=10.0')=0
     OR pg_catalog.strpos(v_definition,'max(m.price_sol)*0.90')=0 THEN
    RAISE EXCEPTION 'Existing Flash Dump protections are not present; refusing to rewrite';
  END IF;

  v_definition := pg_catalog.replace(v_definition,v_needle,v_insert||v_needle);

  IF pg_catalog.strpos(v_definition,'stats.peak_price>=stats.first_price*2.0')=0
     OR pg_catalog.strpos(v_definition,'latest.rn=1')=0
     OR pg_catalog.strpos(v_definition,'latest.received_at>=pg_catalog.now()-interval ''10 seconds''')=0
     OR pg_catalog.strpos(v_definition,'latest.price_sol<latest.p1')=0
     OR pg_catalog.strpos(v_definition,'latest.price_sol<=stats.peak_price*0.9975')=0
     OR pg_catalog.strpos(v_definition,'WHERE flow.sell_sol>=10.0')=0
     OR pg_catalog.strpos(v_definition,'max(m.price_sol)*0.90')=0 THEN
    RAISE EXCEPTION 'Vertical reversal protection validation failed';
  END IF;

  EXECUTE v_definition;
END;
$migration$;

COMMIT;
