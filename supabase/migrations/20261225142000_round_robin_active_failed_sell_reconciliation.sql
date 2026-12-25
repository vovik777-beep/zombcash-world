-- Give every active signed failed SELL a reconciliation turn.
-- NULL timestamps are untouched rows and must be considered before retried rows.
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '15s';

CREATE OR REPLACE FUNCTION public.sniper_live_failed_signed_sell_orders()
RETURNS TABLE(
  order_id uuid,
  telegram_id bigint,
  mint text,
  signature text,
  chain_slot bigint
)
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $function$
  SELECT o.id, o.telegram_id, o.mint, o.signature, o.chain_slot
  FROM sniper.live_orders o
  WHERE o.side = 'sell'
    AND o.status = 'failed'
    AND o.signature IS NOT NULL
    AND o.signature <> ''
    AND (o.fill_reconciliation_attempted_at IS NULL
      OR o.fill_reconciliation_attempted_at <= pg_catalog.now() - interval '30 seconds')
    AND EXISTS (
      SELECT 1
      FROM sniper.positions p
      WHERE p.last_exit_order_id = o.id
        AND p.wallet_id = o.wallet_id
        AND p.status IN ('open','sell_pending','parked')
    )
    AND NOT EXISTS (
      SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id = o.id
    )
  ORDER BY o.fill_reconciliation_attempted_at ASC NULLS FIRST, o.updated_at ASC
  LIMIT 10;
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_failed_signed_sell_orders() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_failed_signed_sell_orders() TO service_role;
