-- Route qualified Smart Money wallet buys into the existing, guarded Live DEX/Jupiter entry path.
-- This does not submit orders itself; the existing live_entry_worker remains the sole executor.

create index if not exists token_trades_smart_money_live_buy_idx
  on sniper.token_trades (trader, received_at desc, event_at desc, id desc)
  where side = 'buy';

create or replace function public.sniper_live_smart_money_entry_candidates()
returns table(
  telegram_id bigint,
  mint text,
  launch_at timestamptz,
  entry_at timestamptz,
  entry_price_sol numeric,
  entry_trader text,
  max_trade_sol numeric,
  max_slippage_bps integer
)
language sql
security definer
set search_path to ''
as $function$
with source_gate as materialized (
  select coalesce((
    select s.enabled
    from public.sniper_smart_money_source_settings s
    where s.singleton is true
    limit 1
  ), false) as enabled
),
eligible_discovery as materialized (
  select dc.*
  from public.sniper_discovery_candidates dc
  where dc.shadow_eligible is true
    and dc.status = 'shadow_eligible'
    and dc.last_seen_at >= pg_catalog.now() - interval '10 minutes'
    and dc.liquidity_usd >= 5000
    and dc.volume_h1_usd >= 3000
    and dc.buys_m5 >= 4
    and dc.independent_buyers_5m >= 3
    and dc.buys_m5 > dc.sells_m5
    and dc.buy_sol_5m >= 1.5 * greatest(dc.sell_sol_5m, 0.001)
    and dc.max_buyer_share_5m <= 0.65
    and dc.change_m5_pct > 0
    and dc.change_m5_pct <= 25
),
recent_wallet_buys as materialized (
  select distinct on (t.mint)
    t.mint, t.event_at, t.received_at, t.price_sol, t.trader
  from sniper.token_trades t
  join public.sniper_smart_money_wallet_scores ws
    on ws.wallet = t.trader
   and ws.qualified is true
   and ws.updated_at >= pg_catalog.now() - interval '10 minutes'
  join eligible_discovery dc on dc.mint = t.mint
  cross join source_gate sg
  where sg.enabled is true
    and t.side = 'buy'
    and t.price_sol > 0
    and t.sol_amount > 0
    and t.token_amount > 0
    and t.trader is not null
    and t.event_at between pg_catalog.now() - interval '15 seconds'
                       and pg_catalog.now() + interval '5 seconds'
    and t.received_at between pg_catalog.now() - interval '15 seconds'
                          and pg_catalog.now() + interval '5 seconds'
    and t.received_at - t.event_at between interval '-2 seconds' and interval '15 seconds'
  order by t.mint, t.event_at desc, t.id desc
)
select
  s.telegram_id,
  b.mint,
  coalesce(c.closed_at, l.event_at, dc.first_seen_at, b.event_at) as launch_at,
  b.event_at as entry_at,
  b.price_sol as entry_price_sol,
  b.trader as entry_trader,
  s.max_trade_sol,
  s.max_slippage_bps
from recent_wallet_buys b
join eligible_discovery dc on dc.mint = b.mint
join sniper.user_settings s
  on s.mode = 'live'
 and s.enabled is true
 and s.live_armed is true
 and s.live_confirmed_at is not null
 and s.max_trade_sol > 0
join sniper.dex_live_settings opt
  on opt.telegram_id = s.telegram_id
 and opt.enabled is true
 and s.max_trade_sol <= opt.max_lot_sol
join sniper.wallets w
  on w.telegram_id = s.telegram_id
 and w.status = 'active'
 and w.custody_mode = 'managed'
 and w.vault_secret_id is not null
left join sniper.launches l on l.mint = b.mint
left join lateral (
  select max(p.closed_at) as closed_at
  from sniper.positions p
  where p.telegram_id = s.telegram_id
    and p.mint = b.mint
    and p.status = 'closed'
) c on true
where
  (not s.exclude_mayhem or l.is_mayhem is not true)
  and (not s.require_socials or exists (
    select 1 from sniper.token_social_status ss
    where ss.mint = b.mint and ss.has_socials is true
  ))
  and not (s.creator_policy = 'first' and (
    l.creator is null
    or (select count(*) from sniper.launches h where h.creator = l.creator) > 1
  ))
  and not (s.creator_policy = 'repeat' and (
    l.creator is null
    or (select count(*) from sniper.launches h where h.creator = l.creator) <= 1
  ))
  and (c.closed_at is null or (opt.allow_reentry is true and b.event_at > c.closed_at))
  and not exists (
    select 1
    from (
      select p.net_pnl_sol, p.closed_at
      from sniper.positions p
      where p.telegram_id = s.telegram_id
        and p.mint = b.mint
        and p.status = 'closed'
        and p.closed_at is not null
      order by p.closed_at desc, p.id desc
      limit 2
    ) recent
    having count(*) = 2
       and bool_and(coalesce(recent.net_pnl_sol, 0) < 0)
       and max(recent.closed_at) > pg_catalog.now() - interval '5 minutes'
  )
  and not exists (
    select 1 from sniper.positions p
    where p.telegram_id = s.telegram_id
      and p.mint = b.mint
      and p.status in ('buy_pending','open','sell_pending','parked')
  )
  and not exists (
    select 1 from sniper.live_orders o
    where o.telegram_id = s.telegram_id
      and o.mint = b.mint
      and o.side = 'buy'
      and (
        o.status in ('prepared','broadcasting','submitted','unknown')
        or (o.status = 'confirmed' and not exists (
          select 1 from sniper.live_order_fills f where f.order_id = o.id
        ))
      )
  )
  and not exists (
    select 1 from sniper.dex_entry_orders r
    where r.telegram_id = s.telegram_id
      and r.mint = b.mint
      and r.cycle_at = coalesce(c.closed_at, 'epoch'::timestamptz)
  )
  and (
    (select count(*) from sniper.positions p
     where p.telegram_id = s.telegram_id
       and p.status in ('buy_pending','open','sell_pending'))
    +
    (select count(*) from sniper.live_orders o
     where o.telegram_id = s.telegram_id
       and o.side = 'buy'
       and (
         o.status in ('prepared','broadcasting','submitted','unknown')
         or (o.status = 'confirmed' and not exists (
           select 1 from sniper.live_order_fills f where f.order_id = o.id
         ))
       ))
  ) < s.max_open_positions
order by b.event_at desc, dc.shadow_score desc nulls last, b.mint
limit 50;
$function$;

revoke all on function public.sniper_live_smart_money_entry_candidates() from public, anon, authenticated;
grant execute on function public.sniper_live_smart_money_entry_candidates() to service_role;

create or replace function public.sniper_live_entry_candidates_mux()
returns table(
  telegram_id bigint,
  mint text,
  launch_at timestamptz,
  entry_at timestamptz,
  entry_price_sol numeric,
  entry_trader text,
  max_trade_sol numeric,
  max_slippage_bps integer,
  execution_route text
)
language sql
security definer
set search_path to ''
as $function$
with dex as materialized (
  select * from public.sniper_live_dex_entry_candidates() with ordinality
),
pump as materialized (
  select * from public.sniper_live_entry_candidates() with ordinality
),
smart_money as materialized (
  select * from public.sniper_live_smart_money_entry_candidates() with ordinality
),
merged as (
  select p.telegram_id,p.mint,p.launch_at,p.entry_at,p.entry_price_sol,p.entry_trader,
         p.max_trade_sol,p.max_slippage_bps,'pump'::text as execution_route,p.ordinality
  from pump p
  where not exists (select 1 from dex d where d.telegram_id=p.telegram_id and d.mint=p.mint)
    and not exists (select 1 from smart_money sm where sm.telegram_id=p.telegram_id and sm.mint=p.mint)
  union all
  select sm.telegram_id,sm.mint,sm.launch_at,sm.entry_at,sm.entry_price_sol,sm.entry_trader,
         sm.max_trade_sol,sm.max_slippage_bps,'jupiter'::text,sm.ordinality
  from smart_money sm
  where not exists (select 1 from pump p where p.telegram_id=sm.telegram_id and p.mint=sm.mint)
  union all
  select d.telegram_id,d.mint,d.launch_at,d.entry_at,d.entry_price_sol,d.entry_trader,
         d.max_trade_sol,d.max_slippage_bps,'jupiter'::text,d.ordinality
  from dex d
  where not exists (select 1 from pump p where p.telegram_id=d.telegram_id and p.mint=d.mint)
    and not exists (select 1 from smart_money sm where sm.telegram_id=d.telegram_id and sm.mint=d.mint)
)
select m.telegram_id,m.mint,m.launch_at,m.entry_at,m.entry_price_sol,m.entry_trader,
       m.max_trade_sol,m.max_slippage_bps,m.execution_route
from merged m
order by m.ordinality, m.execution_route desc
limit 100;
$function$;

revoke all on function public.sniper_live_entry_candidates_mux() from public, anon, authenticated;
grant execute on function public.sniper_live_entry_candidates_mux() to service_role;
