create or replace function public.sniper_live_park_all_active_positions(p_telegram_id bigint)
returns jsonb
language plpgsql
security definer
set search_path = pg_catalog, public, sniper
as $$
declare
  v_moved integer := 0;
  v_skipped integer := 0;
begin
  if p_telegram_id is null or p_telegram_id <= 0 then
    raise exception 'invalid_telegram_id';
  end if;

  with owned_wallets as (
    select id from sniper.wallets where telegram_id = p_telegram_id
  ),
  candidates as (
    select p.id
      from sniper.positions p
      join owned_wallets w on w.id = p.wallet_id
     where p.status in ('open','sell_pending')
       and coalesce(p.quantity,0) > 0
       and not exists (
         select 1 from sniper.live_orders o
          where o.telegram_id = p.telegram_id
            and o.wallet_id = p.wallet_id
            and o.mint = p.mint
            and o.side = 'sell'
            and (
              o.status in ('prepared','broadcasting','submitted','unknown')
              or (o.status = 'confirmed' and not exists (
                select 1 from sniper.live_order_fills f where f.order_id = o.id
              ))
            )
       )
     for update of p skip locked
  ),
  moved as (
    update sniper.positions p
       set status = 'parked',
           parked_at = now(),
           parked_reason = 'manual_force_park_all_active_slots',
           exit_unavailable_since = null,
           exit_unavailable_reason = null,
           updated_at = now()
      from candidates c
     where p.id = c.id
    returning p.id
  )
  select count(*) into v_moved from moved;

  select count(*) into v_skipped
    from sniper.positions p
    join owned_wallets w on w.id = p.wallet_id
   where p.status in ('open','sell_pending')
     and coalesce(p.quantity,0) > 0;

  return jsonb_build_object(
    'ok', true,
    'moved', v_moved,
    'skipped', v_skipped,
    'note', 'Positions with unresolved SELL orders were not parked.'
  );
end;
$$;

revoke all on function public.sniper_live_park_all_active_positions(bigint) from public, anon, authenticated;
grant execute on function public.sniper_live_park_all_active_positions(bigint) to service_role;
