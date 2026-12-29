-- Position-specific, read-only risk. No additional stored market events.
-- A reduced volume threshold requires a fresh real-pool liquidity quote,
-- a fresh SOL/USD quote, and a verified downward leg in the same trade feed.
create or replace function sniper.flash_dump_trade_flow(
    p_latest numeric, p_peak numeric, p_sell numeric, p_buy numeric,
    p_liquidity_usd numeric, p_sol_usd numeric
) returns boolean language sql immutable set search_path = ''
as $$
    select coalesce(
        p_latest > 0 and p_peak > 0 and p_sell > p_buy and p_sell > 0
        and (
            p_latest <= p_peak * 0.90
            or (p_latest <= p_peak * 0.95 and p_liquidity_usd > 0 and p_sol_usd > 0
                and p_sell - p_buy >= greatest(0.1, p_liquidity_usd * 0.03 / nullif(p_sol_usd,0)))
        ), false);
$$;
revoke all on function sniper.flash_dump_trade_flow(numeric,numeric,numeric,numeric,numeric,numeric) from public, anon, authenticated;
grant execute on function sniper.flash_dump_trade_flow(numeric,numeric,numeric,numeric,numeric,numeric) to service_role;

create or replace function public.sniper_live_flash_dump_mints(p_details boolean)
returns table(mint text, position_id uuid, reason text)
language sql stable security definer set search_path = ''
as $function$
with risks as materialized (
    select p.mint,p.id as position_id,
      case when sniper.vertical_position_reversal(p.mint,p.opened_at,p.entry_price)
        then 'vertical_reversal'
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
revoke all on function public.sniper_live_flash_dump_mints(boolean) from public, anon, authenticated;
grant execute on function public.sniper_live_flash_dump_mints(boolean) to service_role;

do $check$ begin
if not sniper.flash_dump_trade_flow(90,100,0.3,0,null,null) then raise exception 'raw flash absent'; end if;
if not sniper.flash_dump_trade_flow(95,100,0.6,0.1,1000,100) then raise exception 'relative flash absent'; end if;
if sniper.flash_dump_trade_flow(95,100,0.2,0.1,1000,100) then raise exception 'weak flow'; end if;
if sniper.flash_dump_trade_flow(95,100,3,0,null,100) then raise exception 'missing liquidity'; end if;
if sniper.flash_dump_trade_flow(99,100,10,0,1000,100) then raise exception 'no drop'; end if;
if sniper.flash_dump_trade_flow(80,100,0.1,0.2,1000,100) then raise exception 'buy dominance'; end if;
if sniper.flash_dump_trade_flow(95,100,5,0,1000,0) then raise exception 'invalid sol price'; end if;
perform count(*) from public.sniper_live_flash_dump_mints(true);
end $check$;
