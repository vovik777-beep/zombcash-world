create or replace function public.sniper_live_unknown_orders()
returns table(order_id uuid, telegram_id bigint, mint text, side text, signature text, chain_slot bigint, created_at timestamptz)
language sql
security definer
set search_path to ''
as $function$
  select o.id,o.telegram_id,o.mint,o.side,o.signature,o.chain_slot,o.created_at
    from sniper.live_orders o
   where o.status='unknown'
     and (o.signature is null or o.signature <> '')
     and (o.unknown_reconciled_at is null or o.unknown_reconciled_at < pg_catalog.now()-interval '15 seconds')
   order by coalesce(o.unknown_reconciled_at,o.updated_at) asc
   limit 5;
$function$;
