-- Preserve confirmed non-SOL quote proceeds for SELL fills without pretending
-- token amounts are SOL. Position quantity/PnL remain SOL-denominated; exact
-- quote proceeds are retained on the immutable fill ledger for later valuation.
ALTER TABLE sniper.live_order_fills
  ADD COLUMN IF NOT EXISTS quote_mint text,
  ADD COLUMN IF NOT EXISTS quote_amount numeric,
  ADD COLUMN IF NOT EXISTS quote_decimals integer;

ALTER TABLE sniper.live_order_fills
  DROP CONSTRAINT IF EXISTS live_order_fills_quote_metadata_check;
ALTER TABLE sniper.live_order_fills
  ADD CONSTRAINT live_order_fills_quote_metadata_check
  CHECK (
    (quote_mint IS NULL AND quote_amount IS NULL AND quote_decimals IS NULL)
    OR
    (quote_mint IS NOT NULL AND quote_amount IS NOT NULL AND quote_amount > 0
      AND quote_decimals IS NOT NULL AND quote_decimals BETWEEN 0 AND 18)
  );

CREATE OR REPLACE FUNCTION public.sniper_live_position_apply_fill_with_quote(
  p_order_id uuid,
  p_token_amount numeric,
  p_sol_amount numeric,
  p_fee_sol numeric,
  p_chain_slot bigint,
  p_block_time timestamptz,
  p_quote_mint text,
  p_quote_amount numeric,
  p_quote_decimals integer
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_result jsonb;
  v_updated integer;
  v_existing sniper.live_order_fills%rowtype;
BEGIN
  IF p_quote_mint IS NULL
     OR p_quote_mint !~ '^[1-9A-HJ-NP-Za-km-z]{32,44}

  -- Reuse the established atomic position/fill accounting and idempotency
  -- guard. This existing RPC accepts zero-SOL SELL fills, but never zero-SOL BUYs.
  v_result := public.sniper_live_position_apply_fill(
    p_order_id,p_token_amount,p_sol_amount,p_fee_sol,p_chain_slot,p_block_time
  );

  SELECT * INTO v_existing
    FROM sniper.live_order_fills
   WHERE order_id = p_order_id
   FOR UPDATE;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'live_quote_fill_row_missing';
  END IF;
  IF v_existing.quote_mint IS NOT NULL
     AND (v_existing.quote_mint <> p_quote_mint
       OR v_existing.quote_amount <> p_quote_amount
       OR v_existing.quote_decimals <> p_quote_decimals) THEN
    RAISE EXCEPTION 'live_quote_fill_conflict';
  END IF;

  UPDATE sniper.live_order_fills
     SET quote_mint = p_quote_mint,
         quote_amount = p_quote_amount,
         quote_decimals = p_quote_decimals
   WHERE order_id = p_order_id
     AND quote_mint IS NULL;
  GET DIAGNOSTICS v_updated = ROW_COUNT;

  RETURN coalesce(v_result,'{}'::jsonb) || pg_catalog.jsonb_build_object(
    'quoteMint',p_quote_mint,
    'quoteAmount',p_quote_amount,
    'quoteDecimals',p_quote_decimals
  );
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_position_apply_fill_with_quote(
  uuid,numeric,numeric,numeric,bigint,timestamptz,text,numeric,integer
) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_position_apply_fill_with_quote(
  uuid,numeric,numeric,numeric,bigint,timestamptz,text,numeric,integer
) TO service_role;
     OR p_quote_amount IS NULL OR p_quote_amount <= 0
     OR p_quote_decimals IS NULL OR p_quote_decimals NOT BETWEEN 0 AND 18
     OR p_sol_amount <> 0 THEN
    RAISE EXCEPTION 'invalid_token_quote_live_fill';
  END IF;

  -- Reuse the established atomic position/fill accounting and idempotency
  -- guard. This existing RPC accepts zero-SOL SELL fills, but never zero-SOL BUYs.
  v_result := public.sniper_live_position_apply_fill(
    p_order_id,p_token_amount,p_sol_amount,p_fee_sol,p_chain_slot,p_block_time
  );

  SELECT * INTO v_existing
    FROM sniper.live_order_fills
   WHERE order_id = p_order_id
   FOR UPDATE;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'live_quote_fill_row_missing';
  END IF;
  IF v_existing.quote_mint IS NOT NULL
     AND (v_existing.quote_mint <> p_quote_mint
       OR v_existing.quote_amount <> p_quote_amount
       OR v_existing.quote_decimals <> p_quote_decimals) THEN
    RAISE EXCEPTION 'live_quote_fill_conflict';
  END IF;

  UPDATE sniper.live_order_fills
     SET quote_mint = p_quote_mint,
         quote_amount = p_quote_amount,
         quote_decimals = p_quote_decimals
   WHERE order_id = p_order_id
     AND quote_mint IS NULL;
  GET DIAGNOSTICS v_updated = ROW_COUNT;

  RETURN coalesce(v_result,'{}'::jsonb) || pg_catalog.jsonb_build_object(
    'quoteMint',p_quote_mint,
    'quoteAmount',p_quote_amount,
    'quoteDecimals',p_quote_decimals
  );
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_position_apply_fill_with_quote(
  uuid,numeric,numeric,numeric,bigint,timestamptz,text,numeric,integer
) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_position_apply_fill_with_quote(
  uuid,numeric,numeric,numeric,bigint,timestamptz,text,numeric,integer
) TO service_role;