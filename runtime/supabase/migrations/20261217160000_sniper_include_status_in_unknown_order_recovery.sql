-- Return current order status so reconciliation can respect the DB transition graph.
DROP FUNCTION IF EXISTS public.sniper_live_unknown_orders();
CREATE FUNCTION public.sniper_live_unknown_orders()
RETURNS TABLE(
  order_id uuid,
  telegram_id bigint,
  mint text,
  side text,
  signature text,
  chain_slot bigint,
  created_at timestamp with time zone,
  status text
)
LANGUAGE sql SECURITY DEFINER SET search_path TO ''
AS $function$
 SELECT o.id,o.telegram_id,o.mint,o.side,o.signature,o.chain_slot,o.created_at,o.status
 FROM sniper.live_orders o
 WHERE (
   (o.status='unknown' AND (o.signature IS NULL OR o.signature<>''))
   OR (o.status='broadcasting' AND o.side IN ('buy','sell') AND o.signature IS NULL
       AND o.created_at<=pg_catalog.now()-interval '180 seconds')
 )
 AND (o.unknown_reconciled_at IS NULL OR o.unknown_reconciled_at<pg_catalog.now()-interval '15 seconds')
 ORDER BY coalesce(o.unknown_reconciled_at,o.updated_at) ASC
 LIMIT 10;
$function$;
REVOKE ALL ON FUNCTION public.sniper_live_unknown_orders() FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_unknown_orders() TO service_role;
