-- Expose the stored transaction signature to the SELL retry preflight.
-- Callers must verify signed terminal SELLs against Solana before retrying.
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '15s';

CREATE OR REPLACE FUNCTION public.sniper_live_order_wallet_get(p_order_id uuid)
RETURNS jsonb
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path TO ''
AS $function$
  SELECT coalesce(
    (
      SELECT pg_catalog.jsonb_build_object(
        'walletId', w.id,
        'publicKey', w.public_key,
        'status', w.status,
        'custodyMode', w.custody_mode,
        'orderStatus', o.status,
        'signature', o.signature
      )
      FROM sniper.live_orders o
      JOIN sniper.wallets w ON w.id = o.wallet_id
      WHERE o.id = p_order_id
    ),
    '{}'::jsonb
  );
$function$;
