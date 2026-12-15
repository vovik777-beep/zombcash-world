-- Archive the specific user-requested stuck order instead of losing its signature/audit trail.
-- Remove it from the active order queue and raise only that user's concurrent-position cap to 2.
begin;

create table if not exists sniper.live_orders_archive
  (like sniper.live_orders including all);

alter table sniper.live_orders_archive
  add column if not exists archived_at timestamptz not null default now(),
  add column if not exists archive_reason text;

do $$
declare
  v_order_id constant uuid := '57103987-9c6f-4d0a-a719-832df58b8e64';
  v_telegram_id bigint;
begin
  select telegram_id into v_telegram_id
    from sniper.live_orders
   where id = v_order_id
   for update;

  if v_telegram_id is null then
    select telegram_id into v_telegram_id
      from sniper.live_orders_archive
     where id = v_order_id;
  end if;

  if v_telegram_id is null then
    raise exception 'requested_unknown_order_not_found';
  end if;

  insert into sniper.live_orders_archive
  select o.*, pg_catalog.now(), 'user_requested_remove_from_active_queue'
    from sniper.live_orders o
   where o.id = v_order_id
  on conflict (id) do nothing;

  if not exists (
    select 1 from sniper.live_orders_archive where id = v_order_id
  ) then
    raise exception 'requested_unknown_order_archive_failed';
  end if;

  delete from sniper.live_orders where id = v_order_id;

  update sniper.user_settings
     set max_open_positions = 2,
         updated_at = pg_catalog.now()
   where telegram_id = v_telegram_id;

  if not found then
    raise exception 'user_sniper_settings_not_found';
  end if;
end $$;

commit;
