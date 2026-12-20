-- Diagnostic-only Vault access for the authenticated API process.
-- No live order is created or transitioned by this function.
CREATE OR REPLACE FUNCTION public.sniper_wallet_diagnostic_secret(
  p_telegram_id bigint,
  p_mint text,
  p_amount numeric
)
RETURNS text
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = ''
AS $function$
  SELECT ds.decrypted_secret
    FROM sniper.wallets w
    JOIN vault.decrypted_secrets ds ON ds.id = w.vault_secret_id
    JOIN sniper.user_settings s ON s.telegram_id = w.telegram_id
    JOIN sniper.launches l ON l.mint = p_mint
   WHERE w.telegram_id = p_telegram_id
     AND w.status = 'active'
     AND w.custody_mode = 'managed'
     AND w.vault_secret_id IS NOT NULL
     AND p_telegram_id IS NOT NULL
     AND p_mint ~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'
     AND p_amount > 0
     AND p_amount <= s.max_trade_sol
   ORDER BY w.created_at DESC
   LIMIT 1;
$function$;
REVOKE ALL ON FUNCTION public.sniper_wallet_diagnostic_secret(bigint, text, numeric) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_wallet_diagnostic_secret(bigint, text, numeric) TO service_role;
