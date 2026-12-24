-- Align entry timing and exit monitoring with the strategy:
-- enter before the parabolic move; reject stale signals after an explosive run;
-- preserve a live mark tape so open positions can exit on fading momentum.
BEGIN;
SET LOCAL lock_timeout='3s';

CREATE TABLE IF NOT EXISTS sniper.live_position_price_marks (
  mint text NOT NULL,
  observed_at timestamptz NOT NULL,
  price_sol numeric NOT NULL CHECK (price_sol > 0),
  PRIMARY KEY (mint, observed_at)
);
REVOKE ALL ON sniper.live_position_price_marks FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, DELETE ON sniper.live_position_price_marks TO service_role;

CREATE OR REPLACE FUNCTION public.sniper_live_position_mark(p_mint text, p_price_sol numeric, p_observed_at timestamp with time zone DEFAULT NULL::timestamp with time zone)
 RETURNS integer
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
declare
  v_count integer;
  v_observed_at timestamptz := coalesce(p_observed_at,pg_catalog.now());
begin
  if p_mint is null or p_price_sol is null or p_price_sol <= 0 then
    raise exception 'invalid_live_position_mark';
  end if;
  -- Do not accept a corrupted future observation that could freeze later valid marks.
  IF v_observed_at > pg_catalog.now() + interval '5 seconds' THEN
    RETURN 0;
  END IF;
  -- Persist every accepted live mark while a position is open. The Exit Worker
  -- can then evaluate momentum even when token_trades is sparse or provider-specific.
  INSERT INTO sniper.live_position_price_marks(mint, observed_at, price_sol)
  SELECT p_mint, v_observed_at, p_price_sol
    FROM sniper.positions p
   WHERE p.mint=p_mint AND p.status='open' AND p.quantity>0
  ON CONFLICT (mint, observed_at) DO NOTHING;
  DELETE FROM sniper.live_position_price_marks
   WHERE mint=p_mint AND observed_at < pg_catalog.now()-interval '24 hours';
  update sniper.positions p
     set last_mark_price = p_price_sol,
         last_mark_at = v_observed_at,
         last_movement_at = case
           when p.last_price_sol is null or p.last_price_sol <= 0 then coalesce(p.last_movement_at,v_observed_at)
           when abs((p_price_sol / p.last_price_sol - 1) * 100) >= coalesce(s.min_price_move_pct,0.5) then v_observed_at
           else p.last_movement_at
         end,
         last_price_sol = p_price_sol,
         expected_exit_sol = p.quantity * p_price_sol,
         gross_pnl_sol = coalesce(p.realized_proceeds_sol,0) + (p.quantity * p_price_sol) - coalesce(p.initial_invested_sol,p.invested_sol),
         net_pnl_sol = coalesce(p.realized_proceeds_sol,0) + (p.quantity * p_price_sol) - coalesce(p.initial_invested_sol,p.invested_sol) - coalesce(p.total_fees_sol,0),
         net_pnl_pct = case
           when coalesce(p.initial_invested_sol,p.invested_sol) > 0
           then ((coalesce(p.realized_proceeds_sol,0) + (p.quantity * p_price_sol) - coalesce(p.initial_invested_sol,p.invested_sol) - coalesce(p.total_fees_sol,0)) / coalesce(p.initial_invested_sol,p.invested_sol)) * 100
           else 0 end,
         peak_net_pnl_pct = greatest(coalesce(p.peak_net_pnl_pct,0), case
           when coalesce(p.initial_invested_sol,p.invested_sol) > 0
           then ((coalesce(p.realized_proceeds_sol,0) + (p.quantity * p_price_sol) - coalesce(p.initial_invested_sol,p.invested_sol) - coalesce(p.total_fees_sol,0)) / coalesce(p.initial_invested_sol,p.invested_sol)) * 100
           else 0 end),
         updated_at = pg_catalog.now()
    from sniper.user_settings s
   where p.telegram_id = s.telegram_id
     and p.mint = p_mint
     and p.status = 'open'
     and (p.last_mark_at IS NULL OR v_observed_at >= p.last_mark_at)
     and (p.last_mark_at IS DISTINCT FROM v_observed_at OR
          p.last_mark_price IS DISTINCT FROM p_price_sol);
  get diagnostics v_count = row_count;
  return v_count;
end;
$function$;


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
        '$.** ? (@.metrics.price_change_5m_pct >= 100)'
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
CREATE OR REPLACE FUNCTION public.sniper_live_flash_dump_mints()
 RETURNS TABLE(mint text)
 LANGUAGE sql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
  SELECT DISTINCT p.mint
    FROM sniper.positions p
   WHERE p.status='open' AND p.quantity>0
     AND (       -- Broad dump: only post-entry sells materially exceed post-entry buys.
       -- Earlier sell pressure belongs to entry qualification, not an exit signal.
       EXISTS (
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
          WHERE flow.sell_sol>=10.0
       )
       OR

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
             FROM (
               SELECT t.price_sol,t.event_at,t.received_at,t.id,t.side
                 FROM sniper.token_trades t
                WHERE t.mint=p.mint AND t.side IN ('buy','sell') AND t.price_sol>0
                  AND t.event_at>=greatest(coalesce(p.opened_at,pg_catalog.now()-interval '60 seconds'),pg_catalog.now()-interval '60 seconds')
                  AND t.event_at<=pg_catalog.now()
               UNION ALL
               SELECT lm.price_sol,lm.observed_at AS event_at,lm.observed_at AS received_at,
                      (extract(epoch FROM lm.observed_at)*1000000)::bigint AS id,'mark'::text AS side
                 FROM sniper.live_position_price_marks lm
                WHERE lm.mint=p.mint
                  AND lm.observed_at>=greatest(coalesce(p.opened_at,pg_catalog.now()-interval '60 seconds'),pg_catalog.now()-interval '60 seconds')
                  AND lm.observed_at<=pg_catalog.now()
             ) m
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
       OR
       -- Existing fast mark-based drawdown guard, anchored after entry.
       EXISTS (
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
     );
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_flash_dump_mints() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_flash_dump_mints() TO service_role;
COMMIT;
