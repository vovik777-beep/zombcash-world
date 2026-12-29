-- Read only the authenticated owner's explicitly requested burn receipts.
-- No ledger/position mutations; never expose these rows to public clients.
CREATE OR REPLACE FUNCTION public.sniper_wallet_burn_receipts(
  p_telegram_id bigint, p_request_ids uuid[]
)
RETURNS jsonb
LANGUAGE sql
STABLE
SECURITY INVOKER
SET search_path TO ''
AS $function$
  SELECT coalesce(pg_catalog.jsonb_agg(
    pg_catalog.jsonb_build_object(
      'request_id', b.request_id,
      'position_id', b.position_id,
      'status', b.status,
      'signature', b.signature,
      'error_code', b.error_code
    ) ORDER BY b.updated_at DESC
  ), '[]'::jsonb)
  FROM sniper.wallet_burns b
  JOIN sniper.wallets w ON w.id = b.wallet_id
    AND w.telegram_id = p_telegram_id AND w.status = 'active' AND w.chain = 'solana'
  WHERE b.telegram_id = p_telegram_id
    AND pg_catalog.cardinality(p_request_ids) BETWEEN 1 AND 25
    AND b.request_id = ANY(p_request_ids);
$function$;
REVOKE ALL ON FUNCTION public.sniper_wallet_burn_receipts(bigint, uuid[]) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_wallet_burn_receipts(bigint, uuid[]) TO service_role;
