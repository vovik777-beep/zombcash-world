-- Read-only ledger inventory for the managed-wallet rent preview.
-- This exposes all recorded position mints/statuses so the UI can distinguish
-- untracked token accounts from tracked but protected positions.
SET LOCAL lock_timeout='3s';

CREATE OR REPLACE FUNCTION public.sniper_wallet_rent_inventory(
  p_telegram_id bigint
) RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $f$
DECLARE
  w sniper.wallets%ROWTYPE;
  mints jsonb;
BEGIN
  SELECT * INTO w
  FROM sniper.wallets
  WHERE telegram_id=p_telegram_id
    AND public_key='2W8h4sKW7CXc3E3ErfQmjMJD2G8Jxzfe9ZmtXqqQgDuA'
    AND status='active'
    AND custody_mode='managed';

  IF NOT FOUND THEN
    RAISE EXCEPTION 'rent_managed_wallet_not_allowlisted';
  END IF;

  SELECT coalesce(
    jsonb_agg(jsonb_build_object('mint', q.mint, 'statuses', q.statuses) ORDER BY q.mint),
    '[]'::jsonb
  ) INTO mints
  FROM (
    SELECT p.mint, array_agg(DISTINCT p.status ORDER BY p.status) AS statuses
    FROM sniper.positions p
    WHERE p.wallet_id=w.id
    GROUP BY p.mint
  ) q;

  RETURN jsonb_build_object('ok', true, 'wallet_id', w.id, 'mints', mints);
END
$f$;

REVOKE ALL ON FUNCTION public.sniper_wallet_rent_inventory(bigint) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_wallet_rent_inventory(bigint) TO service_role;
