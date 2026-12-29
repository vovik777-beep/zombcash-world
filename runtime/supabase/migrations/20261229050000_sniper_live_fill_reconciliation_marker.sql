-- Keep the order-level reconciliation marker in sync with the atomic fill ledger.
-- A fill row is inserted in the same transaction as the position quantity update;
-- therefore its presence is authoritative evidence that the fill was applied.
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '15s';

CREATE OR REPLACE FUNCTION sniper.mark_live_order_fill_reconciled()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
BEGIN
  UPDATE sniper.live_orders
     SET fill_reconciliation_attempted_at = coalesce(fill_reconciliation_attempted_at, pg_catalog.now()),
         fill_reconciled_at = coalesce(fill_reconciled_at, pg_catalog.now()),
         updated_at = pg_catalog.now()
   WHERE id = NEW.order_id
     AND status = 'confirmed';
  RETURN NEW;
END;
$function$;

DROP TRIGGER IF EXISTS live_order_fills_mark_reconciled ON sniper.live_order_fills;
CREATE TRIGGER live_order_fills_mark_reconciled
AFTER INSERT ON sniper.live_order_fills
FOR EACH ROW
EXECUTE FUNCTION sniper.mark_live_order_fill_reconciled();

-- Repair confirmed orders whose fill was already committed before the trigger
-- existed. This does not change fills, positions, balances, or order status.
UPDATE sniper.live_orders o
   SET fill_reconciliation_attempted_at = coalesce(o.fill_reconciliation_attempted_at, f.created_at, pg_catalog.now()),
       fill_reconciled_at = coalesce(o.fill_reconciled_at, f.created_at, pg_catalog.now())
  FROM sniper.live_order_fills f
 WHERE f.order_id = o.id
   AND o.status = 'confirmed'
   AND o.fill_reconciled_at IS NULL;

REVOKE ALL ON FUNCTION sniper.mark_live_order_fill_reconciled() FROM PUBLIC, anon, authenticated;
