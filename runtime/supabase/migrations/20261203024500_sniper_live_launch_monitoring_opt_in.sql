-- Restore shared launch discovery only while at least one Auto Sniper is actively enabled.
-- Paper requires enabled + unarmed; Live requires enabled + explicitly armed.
create or replace function public.sniper_any_launch_monitoring_enabled()
returns boolean
language sql
stable
security definer
set search_path = ''
as $function$
  select exists (
    select 1
    from sniper.user_settings s
    where s.enabled is true
      and (
        (s.mode = 'paper' and s.live_armed is false)
        or
        (s.mode = 'live' and s.live_armed is true)
      )
  );
$function$;

revoke all on function public.sniper_any_launch_monitoring_enabled() from public;
grant execute on function public.sniper_any_launch_monitoring_enabled() to service_role;
