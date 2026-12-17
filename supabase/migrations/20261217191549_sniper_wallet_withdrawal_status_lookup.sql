create or replace function public.sniper_wallet_withdrawal_preflight(p_telegram_id bigint)
returns jsonb language sql stable security definer set search_path = ''
as $function$
  select pg_catalog.jsonb_build_object(
    'pending_orders',
    (select count(*)::integer from sniper.live_orders lo
      where lo.telegram_id=p_telegram_id
        and lo.status in ('prepared','broadcasting','submitted','unknown')),
    'active_withdrawal',
    (select pg_catalog.jsonb_build_object(
        'request_id',ww.request_id,'status',ww.status,'signature',ww.signature,
        'error_code',ww.error_code,'created_at',ww.created_at
     ) from sniper.wallet_withdrawals ww
      where ww.telegram_id=p_telegram_id
        and ww.status in ('prepared','broadcasting','submitted','unknown')
      order by ww.created_at desc limit 1)
  );
$function$;
revoke all on function public.sniper_wallet_withdrawal_preflight(bigint) from public, anon, authenticated;
grant execute on function public.sniper_wallet_withdrawal_preflight(bigint) to service_role;
