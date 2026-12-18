-- Recover signed submitted orders after a restart or lost completion callback.
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '15s';

CREATE OR REPLACE FUNCTION public.sniper_live_unknown_orders()
 RETURNS TABLE(order_id uuid, telegram_id bigint, mint text, side text, signature text, chain_slot bigint, created_at timestamp with time zone, status text)
 LANGUAGE sql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
 SELECT o.id,o.telegram_id,o.mint,o.side,o.signature,o.chain_slot,o.created_at,o.status
 FROM sniper.live_orders o
 WHERE (
   (o.status='unknown' AND (o.signature IS NULL OR o.signature<>''))
   -- A process restart after submitted but before terminal confirmation must
   -- not strand a signed order. Reuse the existing signature reconciler only.
   OR (o.status='submitted' AND o.signature IS NOT NULL AND o.signature<>''
       AND o.updated_at<=pg_catalog.now()-interval '45 seconds')
   OR (o.status='broadcasting' AND o.side IN ('buy','sell') AND o.signature IS NULL
       AND o.created_at<=pg_catalog.now()-interval '180 seconds')
 )
 AND (o.unknown_reconciled_at IS NULL OR o.unknown_reconciled_at<pg_catalog.now()-interval '15 seconds')
 ORDER BY coalesce(o.unknown_reconciled_at,o.updated_at) ASC
 LIMIT 10;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_live_order_unknown_reconciliation_touch(p_order_id uuid)
 RETURNS void
 LANGUAGE sql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
 UPDATE sniper.live_orders SET unknown_reconciled_at=pg_catalog.now()
 WHERE id=p_order_id AND (
   (status='unknown' AND signature IS NOT NULL)
   OR (status='submitted' AND signature IS NOT NULL AND signature<>'')
   OR (status='broadcasting' AND side IN ('buy','sell') AND signature IS NULL)
 );
$function$;
