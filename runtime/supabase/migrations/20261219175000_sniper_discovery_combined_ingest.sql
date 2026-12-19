create or replace function public.sniper_discovery_ingest_batch(p_rows jsonb)
returns integer
language plpgsql
security invoker
set search_path = public, sniper, pg_temp
as $$
declare
  v_count integer := 0;
begin
  v_count := public.sniper_discovery_upsert_batch(p_rows);
  perform public.sniper_discovery_refresh_metrics();
  return v_count;
end;
$$;
revoke all on function public.sniper_discovery_ingest_batch(jsonb) from public, anon, authenticated;
grant execute on function public.sniper_discovery_ingest_batch(jsonb) to service_role;
