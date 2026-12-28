-- Correct newest-first vertical reversal tape. LEAD retrieves the older tick;
-- LAG retrieved a newer tick and inverted both direction and slope. Do not
-- change the 100% exit / 300% entry-arm thresholds or the 10% mark-drawdown guard.
-- Broad flash-dump requires the existing 10 SOL sales minimum AND sell dominance.
-- Review migration: preserve existing function signatures, security and ACLs.
BEGIN;
SET LOCAL lock_timeout='3s';

DO $migration$
DECLARE
  v_signature text;
  v_definition text;
  v_patch record;
  v_matches integer;
BEGIN
  FOR v_signature IN SELECT unnest(ARRAY[
    'public.sniper_live_flash_dump_mints()',
    'public.sniper_live_vertical_reversal_guard(text)',
    'public.sniper_live_vertical_reversal_guard(text,jsonb)'
  ])
  LOOP
    v_definition := pg_catalog.pg_get_functiondef(v_signature::regprocedure);
    FOR v_patch IN
      SELECT * FROM (VALUES
      (1, 'public.sniper_live_flash_dump_mints()', $old$lag(m.price_sol,1) OVER (ORDER BY m.event_at DESC,m.id DESC)$old$, $new$lead(m.price_sol,1) OVER (ORDER BY m.event_at DESC,m.id DESC)$new$),
      (2, 'public.sniper_live_flash_dump_mints()', $old$AND latest.received_at>=pg_catalog.now()-interval '10 seconds'$old$, $new$AND latest.received_at>=pg_catalog.now()-interval '10 seconds'
            AND latest.event_at>=pg_catalog.now()-interval '10 seconds'$new$),
      (3, 'public.sniper_live_flash_dump_mints()', $old$reversals.down_ticks>=3
              OR (grind.gentle_up_ticks>=6 AND fade.fading_ticks>=2)$old$, $new$(reversals.down_ticks>=3 AND latest.price_sol<stats.peak_price)
              OR (grind.gentle_up_ticks>=6 AND fade.fading_ticks>=2
                  AND latest.previous_price IS NOT NULL AND latest.price_sol<=latest.previous_price)$new$),
      (4, 'public.sniper_live_flash_dump_mints()', $old$WHERE flow.sell_sol>=10.0$old$, $new$WHERE flow.sell_sol>=10.0 AND flow.sell_sol>flow.buy_sol$new$),
      (5, 'public.sniper_live_vertical_reversal_guard(text)', $old$lag(t.price_sol) OVER (ORDER BY t.event_at DESC,t.id DESC)$old$, $new$lead(t.price_sol) OVER (ORDER BY t.event_at DESC,t.id DESC)$new$),
      (6, 'public.sniper_live_vertical_reversal_guard(text)', $old$lag(t.event_at) OVER (ORDER BY t.event_at DESC,t.id DESC)$old$, $new$lead(t.event_at) OVER (ORDER BY t.event_at DESC,t.id DESC)$new$),
      (7, 'public.sniper_live_vertical_reversal_guard(text)', $old$FILTER (WHERE rn BETWEEN 5 AND 12 AND previous_price>0)$old$, $new$FILTER (WHERE rn BETWEEN 5 AND 12 AND previous_price>0 AND event_at>previous_at)$new$),
      (8, 'public.sniper_live_vertical_reversal_guard(text)', $old$FILTER (WHERE rn BETWEEN 1 AND 4 AND previous_price>0)$old$, $new$FILTER (WHERE rn BETWEEN 1 AND 4 AND previous_price>0 AND event_at>previous_at)$new$),
      (9, 'public.sniper_live_vertical_reversal_guard(text)', $old$(r.down_ticks>=3 OR$old$, $new$((r.down_ticks>=3 AND EXISTS (SELECT 1 FROM tape x WHERE x.rn=1 AND x.price_sol<s.peak_price)) OR$new$),
      (10, 'public.sniper_live_vertical_reversal_guard(text)', $old$AND g.recent_non_rising>=2
              AND g.recent_end-g.recent_start>=interval '3 seconds'))$old$, $new$AND g.recent_non_rising>=2
              AND EXISTS (SELECT 1 FROM tape x WHERE x.rn=1 AND x.previous_price IS NOT NULL AND x.price_sol<=x.previous_price)
              AND g.recent_end-g.recent_start>=interval '3 seconds'))$new$),
      (11, 'public.sniper_live_vertical_reversal_guard(text)', $old$AND x.received_at>=pg_catalog.now()-interval '10 seconds'$old$, $new$AND x.received_at>=pg_catalog.now()-interval '10 seconds'
                        AND x.event_at>=pg_catalog.now()-interval '10 seconds'$new$),
      (12, 'public.sniper_live_vertical_reversal_guard(text,jsonb)', $old$lag(price_sol) OVER (ORDER BY event_at DESC,seq DESC)$old$, $new$lead(price_sol) OVER (ORDER BY event_at DESC,seq DESC)$new$),
      (13, 'public.sniper_live_vertical_reversal_guard(text,jsonb)', $old$lag(event_at) OVER (ORDER BY event_at DESC,seq DESC)$old$, $new$lead(event_at) OVER (ORDER BY event_at DESC,seq DESC)$new$),
      (14, 'public.sniper_live_vertical_reversal_guard(text,jsonb)', $old$FILTER (WHERE rn BETWEEN 5 AND 12 AND previous_price>0)$old$, $new$FILTER (WHERE rn BETWEEN 5 AND 12 AND previous_price>0 AND event_at>previous_at)$new$),
      (15, 'public.sniper_live_vertical_reversal_guard(text,jsonb)', $old$FILTER (WHERE rn BETWEEN 1 AND 4 AND previous_price>0)$old$, $new$FILTER (WHERE rn BETWEEN 1 AND 4 AND previous_price>0 AND event_at>previous_at)$new$),
      (16, 'public.sniper_live_vertical_reversal_guard(text,jsonb)', $old$(r.down_ticks>=3 OR$old$, $new$((r.down_ticks>=3 AND EXISTS (SELECT 1 FROM tape x WHERE x.rn=1 AND x.price_sol<s.peak_price)) OR$new$),
      (17, 'public.sniper_live_vertical_reversal_guard(text,jsonb)', $old$AND g.recent_non_rising>=2
              AND g.recent_end-g.recent_start>=interval '3 seconds'))$old$, $new$AND g.recent_non_rising>=2
              AND EXISTS (SELECT 1 FROM tape x WHERE x.rn=1 AND x.previous_price IS NOT NULL AND x.price_sol<=x.previous_price)
              AND g.recent_end-g.recent_start>=interval '3 seconds'))$new$),
      (18, 'public.sniper_live_vertical_reversal_guard(text,jsonb)', $old$AND x.received_at>=pg_catalog.now()-interval '10 seconds'$old$, $new$AND x.received_at>=pg_catalog.now()-interval '10 seconds'
                        AND x.event_at>=pg_catalog.now()-interval '10 seconds'$new$)
      ) AS s(ord,signature,old_fragment,new_fragment)
      WHERE s.signature=v_signature ORDER BY ord
    LOOP
      v_matches := (pg_catalog.length(v_definition) -
                     pg_catalog.length(pg_catalog.replace(v_definition,v_patch.old_fragment,''))) /
                    pg_catalog.length(v_patch.old_fragment);
      IF v_matches <> 1 THEN
        RAISE EXCEPTION 'Vertical reversal patch % for % matched % fragments; refusing rewrite',
           v_patch.ord, v_signature, v_matches;
      END IF;
      v_definition := pg_catalog.replace(v_definition,v_patch.old_fragment,v_patch.new_fragment);
    END LOOP;
    EXECUTE v_definition;
  END LOOP;
END;
$migration$;

COMMIT;
