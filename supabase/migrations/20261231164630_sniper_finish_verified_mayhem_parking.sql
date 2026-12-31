-- Finish non-destructive parking independently of price triggers and RPC outages.
-- Only the existing runtime's positive wallet balance + low SOL Mayhem curve
-- proof can start this specific timer. Never use this as proof of burnability.
CREATE OR REPLACE FUNCTION sniper.finish_verified_mayhem_parking()
RETURNS integer
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = ''
AS $function$
DECLARE
  v_updated integer;
BEGIN
  WITH due AS MATERIALIZED (
    SELECT p.id
    FROM sniper.positions p
    WHERE p.status = 'open'
      AND p.quantity > 0
      AND p.exit_unavailable_reason = 'mayhem_curve_below_fee_alternate_routes_unverified'
      AND p.exit_unavailable_since <= pg_catalog.now() - interval '5 minutes'
      AND NOT EXISTS (
        SELECT 1 FROM sniper.live_orders o
        WHERE o.telegram_id = p.telegram_id AND o.wallet_id = p.wallet_id
          AND o.mint = p.mint
          AND (
            o.status IN ('prepared','broadcasting','submitted','unknown')
            OR (o.status = 'confirmed' AND (
              coalesce(o.confirmed_at, o.updated_at) >= p.exit_unavailable_since
              OR (o.side = 'sell' AND NOT EXISTS (
                SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id = o.id
              ))
            ))
          )
      )
    ORDER BY p.exit_unavailable_since, p.id
    LIMIT 20
    FOR UPDATE OF p SKIP LOCKED
  )
  UPDATE sniper.positions p
     SET status = 'parked',
         parked_at = pg_catalog.now(),
         parked_reason = 'mayhem_curve_below_fee; prior_verified; alternate_routes_unverified; balance_preserved',
         exit_unavailable_since = NULL,
         exit_unavailable_reason = NULL,
         updated_at = pg_catalog.now()
    FROM due
   WHERE p.id = due.id
     AND p.status = 'open'
     AND p.quantity > 0
     AND p.exit_unavailable_reason = 'mayhem_curve_below_fee_alternate_routes_unverified'
     AND p.exit_unavailable_since <= pg_catalog.now() - interval '5 minutes';

  GET DIAGNOSTICS v_updated = ROW_COUNT;
  RETURN v_updated;
END;
$function$;

-- No direct client access. The existing pg_cron admin role runs this task.
REVOKE ALL ON FUNCTION sniper.finish_verified_mayhem_parking() FROM PUBLIC, anon, authenticated, service_role;
COMMENT ON FUNCTION sniper.finish_verified_mayhem_parking() IS
  'Only park expired, previously verified Mayhem positions with no unresolved or newer confirmed order. No token movement, valuation change or burn approval.';

-- Named schedule is idempotent. At most 20 position rows per minute;
-- no market data, Solana RPC calls, or signing material are involved.
SELECT cron.schedule('sniper-finish-verified-mayhem-parking', '* * * * *',
                     'SELECT sniper.finish_verified_mayhem_parking();');
