create or replace function public.sniper_live_order_fail_if_prepared(
  p_order_id uuid,
  p_error_code text
)
returns boolean
language plpgsql
security definer
set search_path to ''
as $function$
declare
  v_count integer;
begin
  if p_order_id is null then
    return false;
  end if;

  update sniper.live_orders
     set status = 'failed',
         error_code = nullif(pg_catalog.left(p_error_code, 100), ''),
         updated_at = pg_catalog.now()
   where id = p_order_id
     and status = 'prepared';

  get diagnostics v_count = row_count;
  return v_count = 1;
end;
$function$;

revoke all on function public.sniper_live_order_fail_if_prepared(uuid,text) from public;
grant execute on function public.sniper_live_order_fail_if_prepared(uuid,text) to service_role;