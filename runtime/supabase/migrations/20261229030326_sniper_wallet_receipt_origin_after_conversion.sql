-- Read-only, wallet-scoped provenance for positive token balances. No ledger mutation.
create or replace function public.sniper_wallet_asset_origins(
  p_telegram_id bigint, p_wallet_id uuid, p_mints text[]
) returns jsonb
language sql stable security definer set search_path = ''
as $function$
with selected_wallet as (
  select id, telegram_id from sniper.wallets
  where id=p_wallet_id and telegram_id=p_telegram_id
    and status='active' and chain='solana' and custody_mode='managed'
), mints as (
  select distinct m.mint
  from selected_wallet w cross join unnest(p_mints) m(mint)
  where cardinality(p_mints)<=1000 and m.mint ~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'
), positions as (
  select p.mint, bool_or(p.status in ('open','parked','buy_pending','sell_pending','closing')) as active,
    bool_or(p.status='closed') as closed
  from sniper.positions p join selected_wallet w on p.wallet_id=w.id and p.telegram_id=w.telegram_id
  join mints m on m.mint=p.mint group by p.mint
), receipts as (
  select f.quote_mint mint, sum(f.quote_amount) received
  from sniper.live_order_fills f join selected_wallet w on f.wallet_id=w.id and f.telegram_id=w.telegram_id
  join mints m on m.mint=f.quote_mint where f.side='sell' and f.quote_amount>0 group by f.quote_mint
), conversions as (
  select c.mint, coalesce(sum(c.amount) filter(where c.status='confirmed'),0) used,
    bool_or(c.status='pending') pending
  from sniper.quote_asset_conversions c join selected_wallet w on c.wallet_id=w.id and c.telegram_id=w.telegram_id
  join mints m on m.mint=c.mint group by c.mint
), details as (
  select m.mint, coalesce(p.active,false) active, coalesce(p.closed,false) closed,
    coalesce(r.received,0) received, greatest(0,coalesce(r.received,0)-coalesce(c.used,0)) available,
    coalesce(c.pending,false) pending
  from mints m left join positions p using(mint) left join receipts r using(mint) left join conversions c using(mint)
)
select coalesce(jsonb_agg(jsonb_build_object(
  'mint', mint,
  'origin', case
    when active then 'active_position'
    when mint='So11111111111111111111111111111111111111112' then 'wrapped_sol'
    when closed and (received>0 or pending) then 'mixed'
    when received>0 or pending then 'sale_receipt'
    when closed then 'closed_position_residual'
    else 'unverified' end,
  'received',received::text,'available',available::text,'pending',pending
) order by mint),'[]'::jsonb) from details;
$function$;
revoke all on function public.sniper_wallet_asset_origins(bigint,uuid,text[]) from public, anon, authenticated;
grant execute on function public.sniper_wallet_asset_origins(bigint,uuid,text[]) to service_role;

