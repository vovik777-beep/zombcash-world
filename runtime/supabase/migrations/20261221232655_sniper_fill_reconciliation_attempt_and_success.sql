SET LOCAL lock_timeout = '2s';
SET LOCAL statement_timeout = '15s';
ALTER TABLE sniper.live_orders ADD COLUMN IF NOT EXISTS fill_reconciliation_attempted_at timestamptz;
COMMENT ON COLUMN sniper.live_orders.fill_reconciliation_attempted_at IS 'Latest confirmed-fill reconciliation attempt; not evidence of a recorded fill.';
COMMENT ON COLUMN sniper.live_orders.fill_reconciled_at IS 'Successful reconciliation of a confirmed order only; existence of a live_order_fills row is authoritative.';
CREATE OR REPLACE FUNCTION public.sniper_live_order_fill_reconciliation_touch(p_order_id uuid)
 RETURNS void LANGUAGE sql SECURITY DEFINER SET search_path TO ''
AS $function$
  UPDATE sniper.live_orders o
  SET fill_reconciliation_attempted_at=pg_catalog.now(),
      fill_reconciled_at=CASE WHEN EXISTS (SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id)
        THEN coalesce(o.fill_reconciled_at,pg_catalog.now()) ELSE NULL END
  WHERE o.id=p_order_id AND o.status='confirmed';
$function$;
CREATE OR REPLACE FUNCTION public.sniper_live_unfilled_confirmed_orders()
 RETURNS TABLE(order_id uuid, telegram_id bigint, mint text, side text, signature text, chain_slot bigint)
 LANGUAGE sql SECURITY DEFINER SET search_path TO ''
AS $function$
  SELECT o.id,o.telegram_id,o.mint,o.side,o.signature,o.chain_slot
  FROM sniper.live_orders o
  WHERE o.status='confirmed' AND o.signature IS NOT NULL
    AND (o.fill_reconciliation_attempted_at IS NULL OR o.fill_reconciliation_attempted_at < pg_catalog.now()-interval '15 seconds')
    AND NOT EXISTS (SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id)
  ORDER BY coalesce(o.fill_reconciliation_attempted_at,o.confirmed_at) ASC
  LIMIT 5;
$function$;