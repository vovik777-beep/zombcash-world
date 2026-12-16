-- Park the two on-chain unliquidatable Mayhem positions without falsely
-- recording a sale or closing them. Preserve the rows and original cost basis,
-- record the observed wallet balances/reserves, and release only their active
-- Live position slots. The user's concurrent Live lot cap becomes three.
ALTER TABLE sniper.positions
  ADD COLUMN IF NOT EXISTS parked_at timestamptz,
  ADD COLUMN IF NOT EXISTS parked_reason text,
  ADD COLUMN IF NOT EXISTS parked_wallet_token_balance numeric,
  ADD COLUMN IF NOT EXISTS parked_curve_real_quote_reserves_lamports bigint,
  ADD COLUMN IF NOT EXISTS parked_is_mayhem_mode boolean;

DO $$
DECLARE
  v_telegram_id bigint;
  v_wallet_count integer;
  v_user_count integer;
  v_position_count integer;
  v_updated integer;
BEGIN
  SELECT count(*), count(DISTINCT telegram_id), count(DISTINCT wallet_id), min(telegram_id)
    INTO v_position_count, v_user_count, v_wallet_count, v_telegram_id
    FROM sniper.positions
   WHERE mint IN (
     '9qdSyLJmvHPYo9v12C4Cj4tYSi2JaMjCTZStdf8Ypump',
     'GfLwq7QRpLzaBR3eAFBi1bioFv3z7PtBwbASG3pcxwJ3'
   )
     AND status = 'open';

  IF v_position_count <> 2 OR v_user_count <> 1 OR v_wallet_count <> 1 OR v_telegram_id IS NULL THEN
    RAISE EXCEPTION 'expected_exactly_two_open_positions_for_one_user_wallet; found_positions=%, wallets=%',
      v_position_count, v_wallet_count;
  END IF;

  UPDATE sniper.positions
     SET status = 'parked',
         parked_at = pg_catalog.now(),
         parked_reason = 'untradeable_mayhem_curve_liquidity; no sale was executed',
         parked_wallet_token_balance = CASE mint
           WHEN '9qdSyLJmvHPYo9v12C4Cj4tYSi2JaMjCTZStdf8Ypump' THEN 71759.023923
           WHEN 'GfLwq7QRpLzaBR3eAFBi1bioFv3z7PtBwbASG3pcxwJ3' THEN 57654.063501
         END,
         parked_curve_real_quote_reserves_lamports = CASE mint
           WHEN '9qdSyLJmvHPYo9v12C4Cj4tYSi2JaMjCTZStdf8Ypump' THEN 870
           WHEN 'GfLwq7QRpLzaBR3eAFBi1bioFv3z7PtBwbASG3pcxwJ3' THEN 130371
         END,
         parked_is_mayhem_mode = true,
         updated_at = pg_catalog.now()
   WHERE telegram_id = v_telegram_id
     AND status = 'open'
     AND mint IN (
       '9qdSyLJmvHPYo9v12C4Cj4tYSi2JaMjCTZStdf8Ypump',
       'GfLwq7QRpLzaBR3eAFBi1bioFv3z7PtBwbASG3pcxwJ3'
     );

  GET DIAGNOSTICS v_updated = ROW_COUNT;
  IF v_updated <> 2 THEN
    RAISE EXCEPTION 'parked_position_update_count_mismatch; updated=%', v_updated;
  END IF;

  UPDATE sniper.user_settings
     SET max_open_positions = 3,
         updated_at = pg_catalog.now()
   WHERE telegram_id = v_telegram_id;

  IF NOT FOUND THEN
    RAISE EXCEPTION 'sniper_user_settings_not_found_for_three_lot_cap';
  END IF;
END $$;
