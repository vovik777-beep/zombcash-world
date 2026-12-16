-- Expose only stale unsigned unknown SELLs to the Live exit recovery worker.
-- These are excluded from sniper_live_unknown_orders(), which intentionally
-- lists signed orders only for signature reconciliation.
CREATE OR REPLACE FUNCTION public.sniper_live_unsigned_unknown_sell_candidates()
RETURNS TABLE(
  order_id uuid,
  telegram_id bigint,
  mint text,
  side text,
  signature text,
  created_at timestamptz
)
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $function$
  SELECT o.id,o.telegram_id,o.mint,o.side,o.signature,o.created_at
    FROM sniper.live_orders o
   WHERE o.status = 'unknown'
     AND o.side = 'sell'
     AND o.signature IS NULL
     AND o.created_at < pg_catalog.now() - interval '180 seconds'
   ORDER BY o.created_at ASC
   LIMIT 10;
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_unsigned_unknown_sell_candidates() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_unsigned_unknown_sell_candidates() TO service_role;
