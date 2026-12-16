-- Recover old SELLs that were left in broadcasting before their signature
-- could be persisted. The runtime reconciler only promotes a SELL after it
-- positively identifies exactly one matching confirmed wallet transaction.
CREATE OR REPLACE FUNCTION public.sniper_live_unknown_orders()
RETURNS TABLE(
  order_id uuid,
  telegram_id bigint,
  mint text,
  side text,
  signature text,
  chain_slot bigint,
  created_at timestamp with time zone
)
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $function$
  SELECT o.id,o.telegram_id,o.mint,o.side,o.signature,o.chain_slot,o.created_at
    FROM sniper.live_orders o
   WHERE (
     (
       o.status = 'unknown'
       AND (o.signature IS NULL OR o.signature <> '')
     )
     OR (
       o.status = 'broadcasting'
       AND o.side = 'sell'
       AND o.signature IS NULL
       AND o.created_at <= pg_catalog.now() - interval '180 seconds'
     )
   )
     AND (
       o.unknown_reconciled_at IS NULL
       OR o.unknown_reconciled_at < pg_catalog.now() - interval '15 seconds'
     )
   ORDER BY coalesce(o.unknown_reconciled_at,o.updated_at) ASC
   LIMIT 5;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_live_order_unknown_reconciliation_touch(p_order_id uuid)
RETURNS void
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $function$
  UPDATE sniper.live_orders
     SET unknown_reconciled_at = pg_catalog.now()
   WHERE id = p_order_id
     AND (
       (status = 'unknown' AND signature IS NOT NULL)
       OR (status = 'broadcasting' AND side = 'sell' AND signature IS NULL)
     );
$function$;
