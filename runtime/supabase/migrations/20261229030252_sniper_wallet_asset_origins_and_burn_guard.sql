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
    when closed and (available>0 or pending) then 'mixed'
    when available>0 or pending then 'sale_receipt'
    when closed then 'closed_position_residual'
    else 'unverified' end,
  'received',received::text,'available',available::text,'pending',pending
) order by mint),'[]'::jsonb) from details;
$function$;
revoke all on function public.sniper_wallet_asset_origins(bigint,uuid,text[]) from public, anon, authenticated;
grant execute on function public.sniper_wallet_asset_origins(bigint,uuid,text[]) to service_role;

CREATE OR REPLACE FUNCTION public.sniper_wallet_burn_claim(p_request_id uuid, p_telegram_id bigint, p_wallet_id uuid, p_position_id uuid, p_mint text, p_amount_raw numeric, p_decimals integer)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
declare
    v_position record;
    v_row record;
    v_claimed boolean := false;
begin
    if p_request_id is null or p_telegram_id is null or p_wallet_id is null
       or p_position_id is null or p_mint is null or p_mint !~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'
       or p_amount_raw is null or p_amount_raw <= 0
       or p_decimals is null or p_decimals < 0 or p_decimals > 18 then
        raise exception 'parked_burn_claim_invalid';
    end if;

    select p.* into v_position
      from sniper.positions p
     where p.id = p_position_id
       and p.telegram_id = p_telegram_id
       and p.wallet_id = p_wallet_id
       and p.mint = p_mint
       and p.status = 'parked'
       and p.quantity > 0
     for update;

    if not found then
        raise exception 'parked_position_not_current';
    end if;

    -- Lock the position before the shared wallet/mint locks. This avoids
    -- holding the wallet lock while waiting on a position row that a SELL
    -- transaction may already own before its live-order trigger runs.
    perform pg_advisory_xact_lock(
        hashtextextended('sniper-wallet:' || p_wallet_id::text, 0)
    );
    perform pg_advisory_xact_lock(
        hashtextextended('sniper-wallet-mint:' || p_wallet_id::text || ':' || p_mint, 0)
    );

    if p_amount_raw <> v_position.quantity * power(10::numeric, p_decimals) then
        raise exception 'parked_burn_must_equal_tracked_quantity';
    end if;

    if exists (
        select 1 from sniper.positions p
         where p.telegram_id = p_telegram_id
           and p.wallet_id = p_wallet_id
           and p.mint = p_mint
           and p.id <> p_position_id
           and p.status = 'open'
           and p.quantity > 0
    ) then
        raise exception 'open_position_for_mint_exists';
    end if;

    if exists (
        select 1
          from sniper.live_orders o
         where o.wallet_id = p_wallet_id
           and o.mint = p_mint
           and o.status in ('prepared','broadcasting','submitted','unknown')
    ) then
        raise exception 'pending_live_order_reconciliation_required';
    end if;

    if exists (
        select 1
          from sniper.wallet_withdrawals w
         where w.wallet_id = p_wallet_id
           and w.status in ('prepared','broadcasting','submitted','unknown')
    ) then
        raise exception 'pending_wallet_withdrawal_reconciliation_required';
    end if;

    -- An outstanding sale receipt for the same mint must not be burned as position dust.
    if (select coalesce(sum(f.quote_amount),0) from sniper.live_order_fills f
         where f.wallet_id=p_wallet_id and f.telegram_id=p_telegram_id
           and f.side='sell' and f.quote_mint=p_mint)
       > (select coalesce(sum(c.amount),0) from sniper.quote_asset_conversions c
         where c.wallet_id=p_wallet_id and c.telegram_id=p_telegram_id
           and c.mint=p_mint and c.status='confirmed')
       or exists(select 1 from sniper.quote_asset_conversions c
         where c.wallet_id=p_wallet_id and c.telegram_id=p_telegram_id
           and c.mint=p_mint and c.status='pending') then
        raise exception 'parked_burn_sale_receipt_conflict';
    end if;

    insert into sniper.wallet_burns (
        request_id, telegram_id, wallet_id, position_id, mint, amount_raw, decimals, status
    ) values (
        p_request_id, p_telegram_id, p_wallet_id, p_position_id, p_mint, p_amount_raw, p_decimals, 'prepared'
    )
    on conflict do nothing
    returning * into v_row;

    if found then
        v_claimed := true;
    else
        select * into v_row
          from sniper.wallet_burns
         where request_id = p_request_id;

        if not found then
            select * into v_row
              from sniper.wallet_burns
             where wallet_id = p_wallet_id
               and mint = p_mint
               and status in ('prepared','broadcasting','submitted','unknown')
             order by created_at desc
             limit 1;
        end if;
    end if;

    if v_row.id is null then
        raise exception 'parked_burn_claim_conflict';
    end if;

    return jsonb_build_object(
        'claimed', v_claimed,
        'request_id', v_row.request_id,
        'telegram_id', v_row.telegram_id,
        'wallet_id', v_row.wallet_id,
        'position_id', v_row.position_id,
        'mint', v_row.mint,
        'amount_raw', v_row.amount_raw,
        'decimals', v_row.decimals,
        'status', v_row.status,
        'signature', v_row.signature
    );
end;
$function$;
