-- Raise the same authenticated user's Live Sniper capacity from the previous
-- temporary two-position cap to the requested three concurrent positions.
-- Resolve ownership through the archived order; do not touch any other account.
begin;

do $$
declare
  v_order_id constant uuid := '57103987-9c6f-4d0a-a719-832df58b8e64';
  v_telegram_id bigint;
begin
  if pg_catalog.to_regclass('sniper.live_orders_archive') is null then
    raise exception 'sniper_live_orders_archive_missing';
  end if;

  select telegram_id into v_telegram_id
    from sniper.live_orders_archive
   where id = v_order_id
   limit 1;

  if v_telegram_id is null then
    select telegram_id into v_telegram_id
      from sniper.live_orders
     where id = v_order_id
     limit 1;
  end if;

  if v_telegram_id is null then
    raise exception 'could_not_resolve_sniper_owner_for_three_position_cap';
  end if;

  update sniper.user_settings
     set max_open_positions = 3,
         updated_at = pg_catalog.now()
   where telegram_id = v_telegram_id;

  if not found then
    raise exception 'sniper_user_settings_not_found_for_three_position_cap';
  end if;
end $$;

commit;
