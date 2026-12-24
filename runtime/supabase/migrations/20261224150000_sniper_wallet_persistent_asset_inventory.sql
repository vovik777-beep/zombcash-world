-- Persistent, non-trading inventory for managed-wallet token accounts.
-- This is deliberately separate from positions, trade history, and PnL.
SET LOCAL lock_timeout='3s';

CREATE TABLE IF NOT EXISTS sniper.wallet_asset_inventory (
  wallet_id uuid NOT NULL REFERENCES sniper.wallets(id) ON DELETE CASCADE,
  telegram_id bigint NOT NULL,
  token_account text NOT NULL,
  mint text NOT NULL,
  token_program text NOT NULL,
  amount_raw text NOT NULL,
  decimals integer NOT NULL CHECK (decimals BETWEEN 0 AND 18),
  lamports bigint NOT NULL CHECK (lamports >= 0),
  account_state text,
  inventory_status text NOT NULL CHECK (inventory_status IN (
    'safe_empty_canonical_ata',
    'parked_non_sol_asset',
    'untracked_mint',
    'tracked_not_reclaimable'
  )),
  bucket text NOT NULL CHECK (bucket IN (
    'SAFE TO CLOSE',
    'PARKED NON-SOL ASSETS',
    'UNTRACKED NON-SOL ASSETS',
    'PROTECTED / NOT RECLAIMABLE'
  )),
  position_statuses text[] NOT NULL DEFAULT ARRAY[]::text[],
  safe_to_close boolean NOT NULL DEFAULT false,
  is_current boolean NOT NULL DEFAULT true,
  first_seen_at timestamptz NOT NULL DEFAULT now(),
  last_seen_at timestamptz NOT NULL DEFAULT now(),
  snapshot_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (wallet_id, token_account),
  CHECK (safe_to_close = (inventory_status = 'safe_empty_canonical_ata')),
  CHECK (safe_to_close = false OR amount_raw = '0')
);

CREATE INDEX IF NOT EXISTS wallet_asset_inventory_current_bucket_idx
  ON sniper.wallet_asset_inventory (wallet_id, is_current, bucket);

CREATE INDEX IF NOT EXISTS wallet_asset_inventory_current_mint_idx
  ON sniper.wallet_asset_inventory (wallet_id, mint)
  WHERE is_current;

CREATE OR REPLACE FUNCTION public.sniper_wallet_asset_inventory_sync(
  p_telegram_id bigint,
  p_accounts jsonb
) RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $f$
DECLARE
  w sniper.wallets%ROWTYPE;
  v_snapshot timestamptz := now();
  v_count integer;
BEGIN
  SELECT * INTO w
  FROM sniper.wallets
  WHERE telegram_id = p_telegram_id
    AND public_key = '2W8h4sKW7CXc3E3ErfQmjMJD2G8Jxzfe9ZmtXqqQgDuA'
    AND status = 'active'
    AND custody_mode = 'managed'
  FOR UPDATE;

  IF NOT FOUND THEN
    RAISE EXCEPTION 'rent_managed_wallet_not_allowlisted';
  END IF;

  IF jsonb_typeof(p_accounts) IS DISTINCT FROM 'array' THEN
    RAISE EXCEPTION 'wallet_asset_inventory_invalid_snapshot';
  END IF;
  IF jsonb_array_length(p_accounts) > 1000 THEN
    RAISE EXCEPTION 'wallet_asset_inventory_invalid_snapshot';
  END IF;

  IF EXISTS (
    SELECT 1
    FROM jsonb_to_recordset(p_accounts) AS x(
      address text, mint text, program text, amount text, decimals integer,
      lamports bigint, state text, status text, bucket text,
      "safeToClose" boolean, "positionStatuses" text[]
    )
    WHERE x.address IS NULL OR x.mint IS NULL OR x.program IS NULL
       OR x.amount IS NULL OR x.amount !~ '^[0-9]+$'
       OR x.decimals IS NULL OR x.decimals < 0 OR x.decimals > 18
       OR x.lamports IS NULL OR x.lamports < 0
       OR x.status IS NULL
       OR x.status NOT IN ('safe_empty_canonical_ata','parked_non_sol_asset',
                           'untracked_mint','tracked_not_reclaimable')
       OR x.bucket IS NULL
       OR x.bucket NOT IN ('SAFE TO CLOSE','PARKED NON-SOL ASSETS',
                           'UNTRACKED NON-SOL ASSETS','PROTECTED / NOT RECLAIMABLE')
       OR x.bucket <> CASE x.status
            WHEN 'safe_empty_canonical_ata' THEN 'SAFE TO CLOSE'
            WHEN 'parked_non_sol_asset' THEN 'PARKED NON-SOL ASSETS'
            WHEN 'untracked_mint' THEN 'UNTRACKED NON-SOL ASSETS'
            WHEN 'tracked_not_reclaimable' THEN 'PROTECTED / NOT RECLAIMABLE'
          END
       OR coalesce(x."safeToClose",false) <> (x.status = 'safe_empty_canonical_ata')
       OR (coalesce(x."safeToClose",false) AND x.amount <> '0')
  ) THEN
    RAISE EXCEPTION 'wallet_asset_inventory_invalid_row';
  END IF;

  UPDATE sniper.wallet_asset_inventory
  SET is_current = false, snapshot_at = v_snapshot
  WHERE wallet_id = w.id AND is_current;

  INSERT INTO sniper.wallet_asset_inventory (
    wallet_id, telegram_id, token_account, mint, token_program,
    amount_raw, decimals, lamports, account_state, inventory_status,
    bucket, position_statuses, safe_to_close, is_current,
    first_seen_at, last_seen_at, snapshot_at
  )
  SELECT w.id, p_telegram_id, x.address, x.mint, x.program,
         x.amount, x.decimals, x.lamports, x.state, x.status,
         x.bucket, coalesce(x."positionStatuses", ARRAY[]::text[]),
         coalesce(x."safeToClose",false), true,
         v_snapshot, v_snapshot, v_snapshot
  FROM jsonb_to_recordset(p_accounts) AS x(
    address text, mint text, program text, amount text, decimals integer,
    lamports bigint, state text, status text, bucket text,
    "safeToClose" boolean, "positionStatuses" text[]
  )
  ON CONFLICT (wallet_id, token_account) DO UPDATE SET
    telegram_id = EXCLUDED.telegram_id,
    mint = EXCLUDED.mint,
    token_program = EXCLUDED.token_program,
    amount_raw = EXCLUDED.amount_raw,
    decimals = EXCLUDED.decimals,
    lamports = EXCLUDED.lamports,
    account_state = EXCLUDED.account_state,
    inventory_status = EXCLUDED.inventory_status,
    bucket = EXCLUDED.bucket,
    position_statuses = EXCLUDED.position_statuses,
    safe_to_close = EXCLUDED.safe_to_close,
    is_current = true,
    last_seen_at = v_snapshot,
    snapshot_at = v_snapshot;

  GET DIAGNOSTICS v_count = ROW_COUNT;
  RETURN jsonb_build_object('ok', true, 'wallet_id', w.id,
                            'snapshot_at', v_snapshot, 'accounts', v_count);
END
$f$;

REVOKE ALL ON TABLE sniper.wallet_asset_inventory FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE ON TABLE sniper.wallet_asset_inventory TO service_role;
REVOKE ALL ON FUNCTION public.sniper_wallet_asset_inventory_sync(bigint, jsonb)
  FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_wallet_asset_inventory_sync(bigint, jsonb)
  TO service_role;
