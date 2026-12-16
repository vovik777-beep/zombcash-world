-- Automatically quarantine positions that repeatedly fail with deterministic Pump 6024.
-- Parking preserves cost basis and token quantity; it only removes the position from
-- the active Live exit/slot set. Never park while any sell outcome is unresolved.
CREATE OR REPLACE FUNCTION public.sniper_live_auto_park_repeated_6024()
RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_count integer := 0;
BEGIN
  WITH candidates AS (
    SELECT p.id
      FROM sniper.positions p
     WHERE p.status = 'open'
       AND (
         SELECT count(*)
           FROM (
             SELECT o.status,o.error_code
               FROM sniper.live_orders o
              WHERE o.wallet_id = p.wallet_id
                AND o.telegram_id = p.telegram_id
                AND o.mint = p.mint
                AND o.side = 'sell'
              ORDER BY o.created_at DESC
              LIMIT 3
           ) recent
          WHERE recent.status = 'failed'
            AND recent.error_code = 'pump_program_overflow_6024_after_fresh_quote'
       ) >= 3
       AND NOT EXISTS (
         SELECT 1 FROM sniper.live_orders o
          WHERE o.wallet_id = p.wallet_id
            AND o.telegram_id = p.telegram_id
            AND o.mint = p.mint
            AND o.side = 'sell'
            AND (
              o.status IN ('prepared','broadcasting','submitted','unknown')
              OR (
                o.status = 'confirmed'
                AND o.signature IS NOT NULL
                AND NOT EXISTS (
                  SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id = o.id
                )
              )
            )
       )
       AND EXISTS (
         SELECT 1 FROM sniper.live_orders latest
          WHERE latest.wallet_id = p.wallet_id
            AND latest.telegram_id = p.telegram_id
            AND latest.mint = p.mint
            AND latest.side = 'sell'
            AND latest.status = 'failed'
            AND latest.error_code = 'pump_program_overflow_6024_after_fresh_quote'
            AND latest.created_at = (
              SELECT max(x.created_at) FROM sniper.live_orders x
               WHERE x.wallet_id = p.wallet_id
                 AND x.telegram_id = p.telegram_id
                 AND x.mint = p.mint AND x.side = 'sell'
            )
       )
     FOR UPDATE
  )
  UPDATE sniper.positions p
     SET status = 'parked',
         parked_at = pg_catalog.now(),
         parked_reason = 'auto_parked_repeated_pump_6024; preserved on-chain token balance and cost basis; manual recovery required',
         updated_at = pg_catalog.now()
    FROM candidates c
   WHERE p.id = c.id
     AND p.status = 'open';
  GET DIAGNOSTICS v_count = ROW_COUNT;
  RETURN v_count;
END;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_live_sell_blocked_mints()
RETURNS TABLE(telegram_id bigint, mint text)
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $function$
  SELECT DISTINCT o.telegram_id,o.mint
    FROM sniper.live_orders o
   WHERE o.side = 'sell'
     AND (
       o.status IN ('prepared','broadcasting','submitted','unknown')
       OR (
         o.status = 'confirmed'
         AND o.signature IS NOT NULL
         AND NOT EXISTS (
           SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id = o.id
         )
       )
     );
$function$;
