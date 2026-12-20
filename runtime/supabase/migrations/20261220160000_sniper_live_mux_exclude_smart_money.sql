-- Keep Smart Money strategy isolated from the primary LIVE candidate mux.
-- The Smart Money strategy remains available only through its separate database/workers.
-- Preserve the existing DEX/Pump routing, deduplication, ordering and execution permissions.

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
merged as (
  select p.telegram_id,p.mint,p.launch_at,p.entry_at,p.entry_price_sol,p.entry_trader,
         p.max_trade_sol,p.max_slippage_bps,'pump'::text as execution_route,p.ordinality
  from pump p
  where not exists (
    select 1 from dex d where d.telegram_id=p.telegram_id and d.mint=p.mint
  )
  union all
  select d.telegram_id,d.mint,d.launch_at,d.entry_at,d.entry_price_sol,d.entry_trader,
         d.max_trade_sol,d.max_slippage_bps,'jupiter'::text,d.ordinality
  from dex d
  where not exists (
    select 1 from pump p where p.telegram_id=d.telegram_id and p.mint=d.mint
  )
)
select m.telegram_id,m.mint,m.launch_at,m.entry_at,m.entry_price_sol,m.entry_trader,
       m.max_trade_sol,m.max_slippage_bps,m.execution_route
from merged m
order by m.ordinality,m.execution_route desc
limit 100;
$function$;

revoke all on function public.sniper_live_entry_candidates_mux() from public, anon, authenticated;
grant execute on function public.sniper_live_entry_candidates_mux() to service_role;
