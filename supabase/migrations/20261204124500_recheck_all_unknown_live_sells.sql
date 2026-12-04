CREATE OR REPLACE FUNCTION public.sniper_live_unknown_orders()
RETURNS TABLE(order_id uuid, telegram_id bigint, mint text, side text, signature text, chain_slot bigint)
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $function$
  SELECT o.id, o.telegram_id, o.mint, o.side, o.signature, o.chain_slot
    FROM sniper.live_orders o
   WHERE o.status = 'unknown'
     AND o.signature IS NOT NULL
   ORDER BY COALESCE(o.unknown_reconciled_at, o.updated_at) ASC
   LIMIT 5;
$function$;
