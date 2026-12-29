-- Early weak-start exit: admission, order sizes, stop/TP and staged runner unchanged.
-- A weak entry is a risk *context*, never a BUY veto. Only current sell evidence
-- may trigger the existing emergency SELL path. This is not a mandatory timer.
CREATE OR REPLACE FUNCTION sniper.weak_first_launch_sell_signal(
  p_entry_buy5 numeric, p_peak_pnl numeric, p_entry numeric,
  p_latest numeric, p_tape_peak numeric, p_latest_side text,
  p_buy numeric, p_sell numeric, p_sellers bigint, p_creator_sold boolean
) RETURNS boolean
LANGUAGE sql IMMUTABLE SET search_path TO ''
AS $function$
  SELECT coalesce(
    p_entry_buy5 >= 0 AND p_entry_buy5 < 0.5
    AND p_peak_pnl < 5
    AND p_entry > 0 AND p_latest > 0 AND p_latest <= p_entry * 0.96
    AND p_tape_peak > 0 AND p_tape_peak < p_entry * 1.05
    AND p_latest_side = 'sell'
    AND p_buy >= 0 AND p_sell >= greatest(0.03, p_buy * 1.25)
    AND (p_sellers >= 2 OR p_creator_sold IS TRUE)
  , false);
$function$;

CREATE OR REPLACE FUNCTION sniper.weak_first_launch_reversal(
  p_mint text, p_opened timestamptz, p_entry numeric, p_peak_pnl numeric,
  p_attribution jsonb, p_strategy text, p_check_at timestamptz
) RETURNS boolean
LANGUAGE plpgsql STABLE SET search_path TO ''
AS $function$
DECLARE
  v_entry_buy5 numeric;
  v_creator text;
  v_tape_peak numeric;
  v_flow record;
BEGIN
  -- Scope the extra work to the observed weak First Launch cohort, for the
  -- initial minute only. No minimum holding period: a fresh sell can trigger
  -- as soon as post-fill evidence exists.
  IF p_strategy IS DISTINCT FROM 'first_launch'
     OR p_mint IS NULL OR p_mint='6cCBF9gtyp3c6VmyxUWzETk3yFmxhjvPm15cxicfpump'
     OR p_opened IS NULL OR p_check_at IS NULL
     OR p_opened > p_check_at OR p_opened < p_check_at-interval '60 seconds'
     OR p_entry IS NULL OR p_entry <= 0 OR p_peak_pnl IS NULL OR p_peak_pnl >= 5
     OR p_attribution #>> '{entry_market_snapshot,creator_known}' IS DISTINCT FROM 'true'
     OR jsonb_typeof(p_attribution #> '{entry_market_snapshot,flow_5s,buy_sol_5s}') IS DISTINCT FROM 'number'
  THEN RETURN false; END IF;
  v_entry_buy5 := (p_attribution #>> '{entry_market_snapshot,flow_5s,buy_sol_5s}')::numeric;
  IF v_entry_buy5 < 0 OR v_entry_buy5 >= 0.5 THEN RETURN false; END IF;
  SELECT l.creator INTO v_creator FROM sniper.launches l WHERE l.mint=p_mint;
  IF v_creator IS NULL OR v_creator='' THEN RETURN false; END IF;

  WITH recent AS MATERIALIZED (
    SELECT DISTINCT ON (t.signature) t.id,t.side,t.trader,t.sol_amount,t.price_sol,t.event_at
    FROM sniper.token_trades t
    WHERE t.mint=p_mint
      AND t.event_at BETWEEN greatest(p_opened,p_check_at-interval '5 seconds') AND p_check_at
      AND t.received_at BETWEEN p_check_at-interval '7 seconds' AND p_check_at
      AND t.side IN ('buy','sell') AND t.signature IS NOT NULL
      AND nullif(t.trader,'') IS NOT NULL AND t.price_sol>0
      AND t.sol_amount>0 AND t.token_amount>0
    ORDER BY t.signature,t.event_at DESC,t.id DESC
  )
  SELECT coalesce(sum(r.sol_amount) FILTER (WHERE r.side='buy' AND r.trader IS DISTINCT FROM v_creator),0) AS buy_sol,
         coalesce(sum(r.sol_amount) FILTER (WHERE r.side='sell'),0) AS sell_sol,
         count(DISTINCT r.trader) FILTER (WHERE r.side='sell') AS sellers,
         coalesce(bool_or(r.side='sell' AND r.trader=v_creator),false) AS creator_sold,
         (array_agg(r.side ORDER BY r.event_at DESC,r.id DESC))[1] AS latest_side,
         (array_agg(r.price_sol ORDER BY r.event_at DESC,r.id DESC))[1] AS latest_price,
         max(r.event_at) AS latest_at
    INTO v_flow FROM recent r;
  -- Missing, delayed or recovered tape is not a sell signal.
  IF v_flow.latest_side IS DISTINCT FROM 'sell' OR v_flow.latest_at IS NULL
     OR v_flow.latest_at < p_check_at-interval '3 seconds'
     OR v_flow.latest_price > p_entry * 0.96
     OR v_flow.sell_sol < greatest(0.03,v_flow.buy_sol*1.25)
     OR (v_flow.sellers < 2 AND NOT v_flow.creator_sold)
  THEN RETURN false; END IF;

  SELECT max(t.price_sol) INTO v_tape_peak FROM sniper.token_trades t
  WHERE t.mint=p_mint AND t.event_at BETWEEN p_opened AND p_check_at
    AND t.received_at<=p_check_at AND t.signature IS NOT NULL
    AND t.price_sol>0 AND t.sol_amount>0 AND t.token_amount>0
    AND t.side IN ('buy','sell');
  RETURN sniper.weak_first_launch_sell_signal(
    v_entry_buy5,p_peak_pnl,p_entry,v_flow.latest_price,v_tape_peak,v_flow.latest_side,
    v_flow.buy_sol,v_flow.sell_sol,v_flow.sellers,v_flow.creator_sold);
END;
$function$;

REVOKE ALL ON FUNCTION sniper.weak_first_launch_sell_signal(numeric,numeric,numeric,numeric,numeric,text,numeric,numeric,bigint,boolean) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION sniper.weak_first_launch_reversal(text,timestamptz,numeric,numeric,jsonb,text,timestamptz) FROM PUBLIC, anon, authenticated;

-- Behavioral assertions: independent multi-seller decline and creator dump
-- qualify; missing evidence, growing peak, or fresh BUY recovery must not.
DO $test$
BEGIN
  IF sniper.weak_first_launch_sell_signal(0.2,0,1,0.95,1,'sell',0.02,0.05,2,false) IS DISTINCT FROM true
     OR sniper.weak_first_launch_sell_signal(0.2,0,1,0.95,1,'sell',0.01,0.04,1,true) IS DISTINCT FROM true
     OR sniper.weak_first_launch_sell_signal(0.6,0,1,0.95,1,'sell',0.02,0.05,2,false) IS DISTINCT FROM false
     OR sniper.weak_first_launch_sell_signal(NULL,0,1,0.95,1,'sell',0.02,0.05,2,false) IS DISTINCT FROM false
     OR sniper.weak_first_launch_sell_signal(0.2,6,1,0.95,1,'sell',0.02,0.05,2,false) IS DISTINCT FROM false
     OR sniper.weak_first_launch_sell_signal(0.2,0,1,0.95,1.1,'sell',0.02,0.05,2,false) IS DISTINCT FROM false
     OR sniper.weak_first_launch_sell_signal(0.2,0,1,0.95,1,'buy',0.02,0.05,2,false) IS DISTINCT FROM false
     OR sniper.weak_first_launch_sell_signal(0.2,0,1,0.95,1,'sell',0.10,0.05,2,false) IS DISTINCT FROM false
     OR sniper.weak_first_launch_sell_signal(0.2,0,1,0.95,1,'sell',0.02,0.05,1,false) IS DISTINCT FROM false
     OR sniper.weak_first_launch_sell_signal(0.2,0,1,0.99,1,'sell',0.02,0.05,2,false) IS DISTINCT FROM false
     OR sniper.weak_first_launch_sell_signal(0.2,0,1,NULL,1,NULL,0,0,0,false) IS DISTINCT FROM false
  THEN RAISE EXCEPTION 'weak_first_launch_sell_signal regression'; END IF;
END;
$test$;

-- Preserve the public RPC and its existing service-role-only ACL. A proven
-- early decline uses the already deployed flash_dump emergency SELL/recheck
-- path, which also retains order idempotency, quotes and pending protections.
CREATE OR REPLACE FUNCTION public.sniper_live_flash_dump_mints(p_details boolean)
 RETURNS TABLE(mint text, position_id uuid, reason text)
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
with risks as materialized (
    select p.mint,p.id as position_id,
      case when sniper.vertical_position_reversal(p.mint,p.opened_at,p.entry_price)
        then 'vertical_reversal'
        when sniper.weak_first_launch_reversal(
          p.mint,p.opened_at,p.entry_price,p.peak_net_pnl_pct,p.source_attribution,
          coalesce(p.source_attribution->>'strategy',p.history_entry_strategy),pg_catalog.now())
        then 'flash_dump'
        when exists (
            with recent as materialized (
                select t.id,t.side,t.sol_amount,t.price_sol,t.event_at,t.source,t.signature
                from sniper.token_trades t
                where t.mint=p.mint
                  and t.event_at>=greatest(coalesce(p.opened_at,pg_catalog.now()-interval '15 seconds'),pg_catalog.now()-interval '15 seconds')
                  and t.event_at<=pg_catalog.now()
                  and t.received_at>=pg_catalog.now()-interval '20 seconds'
            ), flow as (
                select coalesce(sum(sol_amount) filter(where side='sell'),0) sell_sol,
                       coalesce(sum(sol_amount) filter(where side='buy'),0) buy_sol
                from recent
            ), latest as (
                select * from recent where price_sol>0 and signature is not null
                order by event_at desc,id desc limit 1
            )
            select 1 from flow
            where (flow.sell_sol>=10.0 and flow.sell_sol>flow.buy_sol)
               or exists (
                 select 1 from latest t
                 where t.side='sell' and t.event_at>=pg_catalog.now()-interval '5 seconds'
                   and t.source is not null
                   and sniper.flash_dump_trade_flow(
                     t.price_sol,
                     (select max(r.price_sol) from recent r
                       where r.source=t.source and r.event_at<t.event_at and r.signature is not null and r.price_sol>0),
                     flow.sell_sol,flow.buy_sol,
                     (select m.liquidity_usd from sniper.paper_price_marks m where m.mint=p.mint
                       and m.source in ('dexscreener','geckoterminal') and m.pair_address is not null
                       and m.liquidity_usd>0 and m.observed_at between pg_catalog.now()-interval '60 seconds' and pg_catalog.now()),
                     (select s.price_usd from sniper.sol_usd_price s where s.singleton_id=1
                       and s.price_usd>0 and s.updated_at between pg_catalog.now()-interval '120 seconds' and pg_catalog.now())
                   )
               )
        )
        or exists (
            select 1
            from (
                select m.price_sol,m.observed_at,max(m.price_sol) over () peak
                from (
                    select m.price_sol,m.observed_at from sniper.paper_price_marks m
                    where m.mint=p.mint and m.price_sol>0
                      and m.observed_at>=greatest(coalesce(p.opened_at,pg_catalog.now()-interval '15 seconds'),pg_catalog.now()-interval '15 seconds')
                      and m.observed_at<=pg_catalog.now()
                    union all
                    select lm.price_sol,lm.observed_at from sniper.live_position_price_marks lm
                    where lm.mint=p.mint and lm.price_sol>0
                      and lm.observed_at>=greatest(coalesce(p.opened_at,pg_catalog.now()-interval '15 seconds'),pg_catalog.now()-interval '15 seconds')
                      and lm.observed_at<=pg_catalog.now()
                ) m
                order by m.observed_at desc,m.price_sol desc limit 1
            ) mark where mark.price_sol<=mark.peak*0.90
        )
        then 'flash_dump' end as reason
    from sniper.positions p
    where p.status='open' and p.quantity>0 and p_details is true
)
select r.mint,r.position_id,r.reason from risks r where r.reason is not null;
$function$;
