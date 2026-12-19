create table if not exists public.sniper_discovery_state (
  state_key text primary key,
  last_metrics_refresh_at timestamptz,
  updated_at timestamptz not null default now()
);
alter table public.sniper_discovery_state enable row level security;
revoke all on public.sniper_discovery_state from anon, authenticated;
grant select,insert,update,delete on public.sniper_discovery_state to service_role;
insert into public.sniper_discovery_state(state_key,last_metrics_refresh_at)
values ('metrics', now() - interval '10 minutes')
on conflict (state_key) do nothing;

create or replace function public.sniper_discovery_ingest_batch(p_rows jsonb)
returns integer
language plpgsql
security invoker
set search_path = public, sniper, pg_temp
as $$
declare
  v_count integer := 0;
  v_last_refresh timestamptz;
begin
  v_count := public.sniper_discovery_upsert_batch(p_rows);
  insert into public.sniper_discovery_state(state_key,last_metrics_refresh_at)
  values ('metrics', null)
  on conflict (state_key) do nothing;
  select last_metrics_refresh_at into v_last_refresh
  from public.sniper_discovery_state
  where state_key='metrics'
  for update;
  if v_last_refresh is null or v_last_refresh < now() - interval '3 minutes' then
    perform public.sniper_discovery_refresh_metrics();
    update public.sniper_discovery_state
       set last_metrics_refresh_at=now(), updated_at=now()
     where state_key='metrics';
  end if;
  return v_count;
end;
$$;
revoke all on function public.sniper_discovery_ingest_batch(jsonb) from public, anon, authenticated;
grant execute on function public.sniper_discovery_ingest_batch(jsonb) to service_role;
