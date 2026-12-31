-- Park an open position only after the backend has freshly verified the exact
-- positive wallet token balance, checked every SELL venue with unsigned simulation,
-- and the unavailable-exit timer has persisted for at least five minutes.
-- This RPC rechecks quantity and unresolved SELL orders atomically. It never burns,
-- transfers, closes, or changes the recorded token quantity/cost basis.
CREATE OR REPLACE FUNCTION public.sniper_live_position_park_after_verified_exit_failure(
  p_position_id uuid,
  p_verified_quantity numeric,
  p_reason text DEFAULT 'verified_wallet_balance_and_all_sell_routes_unavailable',
  p_min_age_seconds integer DEFAULT 300
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_updated integer;
BEGIN
  IF p_position_id IS NULL
     OR p_verified_quantity IS NULL
     OR p_verified_quantity <= 0
     OR p_min_age_seconds < 300 THEN
    RETURN false;
  END IF;

  UPDATE sniper.positions p
     SET status = 'parked',
         parked_at = pg_catalog.now(),
         parked_reason = left(coalesce(nullif(p_reason, ''), 'verified_exit_unavailable'), 120),
         exit_unavailable_since = NULL,
         exit_unavailable_reason = NULL,
         updated_at = pg_catalog.now()
   WHERE p.id = p_position_id
     AND p.status = 'open'
     AND p.quantity > 0
     AND p.quantity = p_verified_quantity
     AND p.exit_unavailable_since IS NOT NULL
     AND p.exit_unavailable_since <= pg_catalog.now()
         - pg_catalog.make_interval(secs => p_min_age_seconds)
     AND NOT EXISTS (
       SELECT 1
         FROM sniper.live_orders o
        WHERE o.telegram_id = p.telegram_id
          AND o.wallet_id = p.wallet_id
          AND o.mint = p.mint
          AND o.side = 'sell'
          AND (
            o.status IN ('prepared', 'broadcasting', 'submitted', 'unknown')
            OR (
              o.status = 'confirmed'
              AND NOT EXISTS (
                SELECT 1
                  FROM sniper.live_order_fills f
                 WHERE f.order_id = o.id
              )
            )
          )
     );

  GET DIAGNOSTICS v_updated = ROW_COUNT;
  RETURN v_updated = 1;
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_position_park_after_verified_exit_failure(uuid, numeric, text, integer)
  FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_position_park_after_verified_exit_failure(uuid, numeric, text, integer)
  TO service_role;
