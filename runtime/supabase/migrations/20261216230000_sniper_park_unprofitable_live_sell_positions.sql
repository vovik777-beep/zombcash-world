-- Persist economically untradeable Live positions without recording a sale.
-- The caller must first obtain a fresh unsigned simulation and pass its gross
-- SOL proceeds and full transaction fee. No wallet transaction is signed here.
ALTER TABLE sniper.positions
  ADD COLUMN IF NOT EXISTS parked_at timestamptz,
  ADD COLUMN IF NOT EXISTS parked_reason text,
  ADD COLUMN IF NOT EXISTS parked_expected_proceeds_lamports bigint,
  ADD COLUMN IF NOT EXISTS parked_transaction_fee_lamports bigint;

ALTER TABLE sniper.positions
  DROP CONSTRAINT IF EXISTS positions_status_check;
ALTER TABLE sniper.positions
  ADD CONSTRAINT positions_status_check
  CHECK (status = ANY (ARRAY[
    'watching'::text, 'buy_pending'::text, 'open'::text,
    'sell_pending'::text, 'closed'::text, 'failed'::text,
    'blocked'::text, 'parked'::text
  ]));

CREATE OR REPLACE FUNCTION public.sniper_live_position_park_unprofitable(
  p_position_id uuid,
  p_expected_proceeds_lamports bigint,
  p_transaction_fee_lamports bigint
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
     OR p_expected_proceeds_lamports IS NULL
     OR p_transaction_fee_lamports IS NULL
     OR p_expected_proceeds_lamports < 0
     OR p_transaction_fee_lamports < 0
     OR p_expected_proceeds_lamports > p_transaction_fee_lamports THEN
    RETURN false;
  END IF;

  UPDATE sniper.positions
     SET status = 'parked',
         parked_at = pg_catalog.now(),
         parked_reason = 'unsigned_sell_simulation_proceeds_do_not_exceed_full_transaction_fee',
         parked_expected_proceeds_lamports = p_expected_proceeds_lamports,
         parked_transaction_fee_lamports = p_transaction_fee_lamports,
         updated_at = pg_catalog.now()
   WHERE id = p_position_id
     AND status = 'open';

  GET DIAGNOSTICS v_updated = ROW_COUNT;
  RETURN v_updated = 1;
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_position_park_unprofitable(uuid,bigint,bigint)
  FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_position_park_unprofitable(uuid,bigint,bigint)
  TO service_role;
