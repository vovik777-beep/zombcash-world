-- Reject parabolic 15-second entries and exit open positions on a 10% flash dump.
-- Applies the same 15-second entry gate to Paper and Live; Live exits use a dedicated RPC.
DO $migration$
DECLARE v_paper text; v_live text;
BEGIN
  SELECT pg_catalog.pg_get_functiondef('public.sniper_paper_engine_process(text)'::regprocedure) INTO v_paper;
  IF pg_catalog.strpos(v_paper,'v_flash_peak numeric') = 0 THEN
    v_paper := pg_catalog.replace(v_paper,'v_reason text; v_entered integer := 0;','v_reason text; v_flash_peak numeric; v_micro_first numeric; v_micro_last numeric; v_micro_peak numeric; v_micro_count integer; v_entered integer := 0;');
    v_paper := pg_catalog.replace(v_paper,'  for v_user in',$insert$
  SELECT count(*)::integer,
         (array_agg(m.price_sol ORDER BY m.observed_at ASC))[1],
         (array_agg(m.price_sol ORDER BY m.observed_at DESC))[1],
         max(m.price_sol)
    INTO v_micro_count, v_micro_first, v_micro_last, v_micro_peak
    FROM sniper.paper_price_marks m
   WHERE m.mint=p_mint AND m.price_sol>0
     AND m.observed_at>=v_now-interval '15 seconds'
     AND m.observed_at<=v_now;

  for v_user in
$insert$);
    v_paper := pg_catalog.replace(v_paper,'v_reason:=case when v_pct<=-v_user.stop_loss_pct then ''stop''','v_reason:=case when v_flash_peak is not null and v_flash_peak>0 and v_position_price<=v_flash_peak*0.90 then ''flash_dump'' when v_pct<=-v_user.stop_loss_pct then ''stop''');
    v_paper := pg_catalog.replace(v_paper,'or v_latest_side is distinct from ''buy'' then','or v_latest_side is distinct from ''buy''
       or coalesce(v_micro_count,0)<2
       or v_micro_first is null or v_micro_first<=0
       or v_micro_last>v_micro_first*1.25
       or v_micro_last<v_micro_peak*0.90 then');
    v_paper := pg_catalog.replace(v_paper,
      '    if found then
      if v_mark_price is null',
      '    if found then
      SELECT max(m.price_sol) INTO v_flash_peak FROM sniper.paper_price_marks m WHERE m.mint=p_mint AND m.price_sol>0 AND m.observed_at>=v_now-interval ''15 seconds'' AND m.observed_at<=v_now;
      if v_mark_price is null');
    IF pg_catalog.strpos(v_paper,'INTO v_flash_peak')=0 OR pg_catalog.strpos(v_paper,'v_micro_count, v_micro_first')=0 OR pg_catalog.strpos(v_paper,'flash_dump')=0 THEN
      RAISE EXCEPTION 'Paper flash-protection patch did not apply completely';
    END IF;
    EXECUTE v_paper;
  END IF;

  SELECT pg_catalog.pg_get_functiondef('public.sniper_live_entry_candidates()'::regprocedure) INTO v_live;
  IF pg_catalog.strpos(v_live,'interval ''15 seconds''')=0 THEN
    v_live := pg_catalog.replace(v_live,'AND stats.last_price >= stats.peak_price * 0.88',$livefilter$
    AND stats.last_price >= stats.peak_price * 0.90
    AND (SELECT count(*) FROM sniper.token_trades t WHERE t.mint=l.mint AND t.price_sol>0 AND t.event_at>=pg_catalog.now()-interval '15 seconds' AND t.event_at<=pg_catalog.now()) >= 2
    AND (SELECT (array_agg(t.price_sol ORDER BY t.event_at DESC,t.id DESC))[1] FROM sniper.token_trades t WHERE t.mint=l.mint AND t.price_sol>0 AND t.event_at>=pg_catalog.now()-interval '15 seconds' AND t.event_at<=pg_catalog.now())
      <= (SELECT (array_agg(t.price_sol ORDER BY t.event_at ASC,t.id ASC))[1]*1.25 FROM sniper.token_trades t WHERE t.mint=l.mint AND t.price_sol>0 AND t.event_at>=pg_catalog.now()-interval '15 seconds' AND t.event_at<=pg_catalog.now())
    AND (SELECT (array_agg(t.price_sol ORDER BY t.event_at DESC,t.id DESC))[1] FROM sniper.token_trades t WHERE t.mint=l.mint AND t.price_sol>0 AND t.event_at>=pg_catalog.now()-interval '15 seconds' AND t.event_at<=pg_catalog.now())
      >= (SELECT max(t.price_sol)*0.90 FROM sniper.token_trades t WHERE t.mint=l.mint AND t.price_sol>0 AND t.event_at>=pg_catalog.now()-interval '15 seconds' AND t.event_at<=pg_catalog.now())
$livefilter$);
    IF pg_catalog.strpos(v_live,'interval ''15 seconds''')=0 THEN RAISE EXCEPTION 'Live flash filter patch failed'; END IF;
    EXECUTE v_live;
  END IF;
END;
$migration$;

CREATE OR REPLACE FUNCTION public.sniper_live_flash_dump_mints()
RETURNS TABLE(mint text) LANGUAGE sql SECURITY DEFINER SET search_path=''
AS $function$
 SELECT DISTINCT p.mint
 FROM sniper.positions p
 JOIN LATERAL (
   SELECT m.price_sol FROM sniper.paper_price_marks m
   WHERE m.mint=p.mint AND m.price_sol>0
     AND m.observed_at>=pg_catalog.now()-interval '15 seconds'
     AND m.observed_at<=pg_catalog.now()
   ORDER BY m.observed_at DESC LIMIT 1
 ) current_mark ON true
 WHERE p.status='open'
   AND current_mark.price_sol <= (
     SELECT max(m.price_sol)*0.90 FROM sniper.paper_price_marks m
     WHERE m.mint=p.mint AND m.price_sol>0
       AND m.observed_at>=pg_catalog.now()-interval '15 seconds'
       AND m.observed_at<=pg_catalog.now()
   );
$function$;
REVOKE ALL ON FUNCTION public.sniper_live_flash_dump_mints() FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_flash_dump_mints() TO service_role;
