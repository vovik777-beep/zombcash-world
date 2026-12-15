-- Include the original order creation time so the reconciler can distinguish
-- a still-live recent-blockhash transaction from an expired stale submission.
drop function if exists public.sniper_live_unknown_orders();

create function public.sniper_live_unknown_orders()
returns table(
  order_id uuid,
  telegram_id bigint,
  mint text,
  side text,
  signature text,
  chain_slot bigint,
  created_at timestamptz
)
language sql
security definer
set search_path to ''
as $function$
  select o.id,o.telegram_id,o.mint,o.side,o.signature,o.chain_slot,o.created_at
    from sniper.live_orders o
   where o.status='unknown'
     and o.signature is not null
     and (o.unknown_reconciled_at is null or o.unknown_reconciled_at < pg_catalog.now()-interval '15 seconds')
   order by coalesce(o.unknown_reconciled_at,o.updated_at) asc
   limit 5;
$function$;

revoke all on function public.sniper_live_unknown_orders() from public, anon, authenticated;
grant execute on function public.sniper_live_unknown_orders() to service_role;
