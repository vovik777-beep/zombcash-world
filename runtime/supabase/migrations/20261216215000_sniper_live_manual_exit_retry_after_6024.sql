-- Allow an owner-requested manual retry after a deterministic unsigned
-- Pump 6024 simulation failure. Automated retries remain blocked.
CREATE OR REPLACE FUNCTION public.sniper_live_manual_exit_retry_allowed(
  p_telegram_id bigint,
  p_position_id uuid
)
RETURNS boolean
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path TO ''
AS $function$
  SELECT EXISTS (
    SELECT 1
      FROM sniper.positions p
      JOIN sniper.live_orders o
        ON o.id = p.last_exit_order_id
       AND o.telegram_id = p.telegram_id
       AND o.wallet_id = p.wallet_id
       AND o.mint = p.mint
       AND o.side = 'sell'
     WHERE p.id = p_position_id
       AND p.telegram_id = p_telegram_id
       AND p.status = 'open'
       AND o.status = 'failed'
       AND o.signature IS NULL
       AND o.error_code = 'pump_program_overflow_6024_after_fresh_quote'
       AND EXISTS (
         SELECT 1
           FROM sniper.wallets w
          WHERE w.id = p.wallet_id
            AND w.telegram_id = p.telegram_id
            AND w.status = 'active'
            AND w.custody_mode = 'managed'
            AND w.vault_secret_id IS NOT NULL
       )
       AND NOT EXISTS (
         SELECT 1
           FROM sniper.live_orders pending
          WHERE pending.telegram_id = p.telegram_id
            AND pending.wallet_id = p.wallet_id
            AND pending.mint = p.mint
            AND pending.side = 'sell'
            AND pending.status IN ('prepared','broadcasting','submitted','unknown')
       )
  );
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_manual_exit_retry_allowed(bigint,uuid)
  FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_manual_exit_retry_allowed(bigint,uuid)
  TO service_role;
