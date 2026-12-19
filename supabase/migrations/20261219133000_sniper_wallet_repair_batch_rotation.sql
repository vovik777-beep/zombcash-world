-- Rotate unavailable wallet rows fairly: each retry updates updated_at,
-- moving the attempted rows behind older unattempted rows for the next batch.
CREATE OR REPLACE FUNCTION public.sniper_wallet_missing_transaction_signatures(
  p_telegram_id bigint,
  p_wallet_id uuid,
  p_limit integer DEFAULT 25
)
RETURNS TABLE(signature text, slot bigint, "blockTime" bigint)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = ''
AS $$
BEGIN
  IF p_telegram_id IS NULL OR p_telegram_id <= 0 OR p_wallet_id IS NULL THEN
    RAISE EXCEPTION 'invalid_wallet_transaction_repair_request';
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM sniper.wallets w
    WHERE w.id = p_wallet_id AND w.telegram_id = p_telegram_id
      AND w.chain = 'solana' AND w.status = 'active'
  ) THEN
    RAISE EXCEPTION 'wallet_owner_mismatch';
  END IF;

  RETURN QUERY
  SELECT wt.signature, wt.slot, wt.block_time
  FROM sniper.wallet_transactions wt
  WHERE wt.wallet_id = p_wallet_id
    AND wt.telegram_id = p_telegram_id
    AND wt.accounting_status = 'unavailable'
  ORDER BY wt.updated_at ASC, wt.block_time DESC NULLS LAST
  LIMIT greatest(1, least(coalesce(p_limit, 25), 25));
END;
$$;

REVOKE ALL ON FUNCTION public.sniper_wallet_missing_transaction_signatures(bigint, uuid, integer)
  FROM public, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_wallet_missing_transaction_signatures(bigint, uuid, integer)
  TO service_role;
