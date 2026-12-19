-- Persist the global Smart Money source switch controlled from Sniper settings.
create table if not exists public.sniper_smart_money_source_settings (
  singleton boolean primary key default true check (singleton is true),
  enabled boolean not null default true,
  updated_by bigint,
  updated_at timestamptz not null default now()
);

insert into public.sniper_smart_money_source_settings(singleton,enabled)
values (true,true)
on conflict (singleton) do nothing;

alter table public.sniper_smart_money_source_settings enable row level security;
revoke all on public.sniper_smart_money_source_settings from public,anon,authenticated;
grant select,insert,update,delete on public.sniper_smart_money_source_settings to service_role;
