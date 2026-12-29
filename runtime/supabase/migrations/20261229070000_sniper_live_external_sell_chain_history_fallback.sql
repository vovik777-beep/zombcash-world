-- Recover full-position external SELLs even when the short-lived mint trade feed missed them.
-- The worker must first verify a complete wallet-history scan, a finalized transaction,
-- the exact wallet-owned token delta, the supported swap route, and zero remaining balance.
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '20s';

ALTER TABLE sniper.token_trades
  DROP CONSTRAINT IF EXISTS token_trades_source_check;

ALTER TABLE sniper.token_trades
  ADD CONSTRAINT token_trades_source_check
  CHECK (source = ANY (ARRAY[
    'pumpdev'::text,
    'pumpportal'::text,
    'shrine'::text,
    'helius_standard_ws'::text,
    'legacy_unattributed'::text,
    'chain_reconciled'::text
  ]));

CREATE OR REPLACE FUNCTION public.sniper_live_external_failed_sell_candidates()
RETURNS TABLE(
  failed_order_id uuid,
  failed_order_signature text,
  failed_order_created_at timestamptz,
  position_id uuid,
  telegram_id bigint,
  wallet_id uuid,
  mint text,
  expected_quantity numeric,
  signature text,
  event_token_amount numeric,
  event_at timestamptz
)
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $function$
  SELECT failed.id,
         failed.signature,
         failed.created_at,
         p.id,
         p.telegram_id,
         p.wallet_id,
         p.mint,
         p.quantity,
         event.signature,
         event.token_amount,
         event.event_at
    FROM sniper.positions p
    JOIN LATERAL (
      SELECT o.id, o.signature, o.created_at
        FROM sniper.live_orders o
       WHERE o.telegram_id = p.telegram_id
         AND o.wallet_id = p.wallet_id
         AND o.mint = p.mint
         AND o.side = 'sell'
         AND o.status = 'failed'
         AND o.error_code = 'confirmed_sell_chain_failure'
         AND o.signature IS NOT NULL
         AND o.signature <> ''
         AND o.amount_unit = 'token'
         AND o.amount = p.quantity
         AND o.created_at >= p.opened_at
         AND o.created_at >= pg_catalog.now() - interval '3 hours'
         AND NOT EXISTS (
           SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id = o.id
         )
       ORDER BY o.created_at DESC
       LIMIT 1
    ) failed ON true
    JOIN sniper.wallets w
      ON w.id = p.wallet_id
     AND w.telegram_id = p.telegram_id
     AND w.chain = 'solana'
     AND w.status = 'active'
    LEFT JOIN LATERAL (
      SELECT tt.signature,
             sum(tt.token_amount) AS token_amount,
             min(tt.event_at) AS event_at
        FROM sniper.token_trades tt
       WHERE tt.trader = w.public_key
         AND tt.mint = p.mint
         AND tt.side = 'sell'
         AND tt.signature IS NOT NULL
         AND tt.signature <> ''
         AND tt.signature <> failed.signature
         AND tt.event_at IS NOT NULL
         AND tt.event_at >= failed.created_at
         AND tt.event_at <= pg_catalog.now() - interval '2 seconds'
       GROUP BY tt.signature
      HAVING sum(tt.token_amount) = p.quantity
       ORDER BY min(tt.event_at) ASC
       LIMIT 1
    ) event ON true
   WHERE p.status = 'open'
     AND p.quantity > 0
     AND NOT EXISTS (
       SELECT 1
         FROM sniper.live_orders pending
        WHERE pending.telegram_id = p.telegram_id
          AND pending.wallet_id = p.wallet_id
          AND pending.mint = p.mint
          AND (
            pending.status IN ('prepared','broadcasting','submitted','unknown')
            OR (
              pending.status = 'confirmed'
              AND pending.signature IS NOT NULL
              AND NOT EXISTS (
                SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id = pending.id
              )
            )
          )
     )
     AND NOT EXISTS (
       SELECT 1
         FROM sniper.live_orders known
        WHERE event.signature IS NOT NULL
          AND known.signature = event.signature
     )
     AND NOT EXISTS (
       SELECT 1
         FROM sniper.position_external_sell_fills existing
        WHERE event.signature IS NOT NULL
          AND existing.wallet_id = p.wallet_id
          AND existing.signature = event.signature
          AND existing.mint = p.mint
     )
   ORDER BY coalesce(event.event_at, failed.created_at) ASC
   LIMIT 20;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_live_external_sell_trade_event_record(
  p_mint text,
  p_signature text,
  p_trader text,
  p_token_amount numeric,
  p_sol_amount numeric,
  p_event_at timestamptz
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_existing sniper.token_trades%rowtype;
BEGIN
  IF p_mint IS NULL OR p_mint !~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'
     OR p_signature IS NULL OR p_signature !~ '^[1-9A-HJ-NP-Za-km-z]{80,100}$'
     OR p_trader IS NULL OR p_trader = ''
     OR p_token_amount IS NULL OR p_token_amount <= 0
     OR p_sol_amount IS NULL OR p_sol_amount <= 0
     OR p_event_at IS NULL THEN
    RAISE EXCEPTION 'invalid_chain_reconciled_trade_event';
  END IF;

  IF NOT EXISTS (
    SELECT 1
      FROM sniper.wallets w
     WHERE w.public_key = p_trader
       AND w.chain = 'solana'
       AND w.status = 'active'
  ) THEN
    RAISE EXCEPTION 'chain_reconciled_trade_wallet_not_active';
  END IF;

  INSERT INTO sniper.token_trades (
    mint, signature, trader, side, sol_amount, token_amount,
    price_sol, event_at, received_at, source
  ) VALUES (
    p_mint, p_signature, p_trader, 'sell', p_sol_amount, p_token_amount,
    p_sol_amount / p_token_amount, p_event_at, pg_catalog.now(), 'chain_reconciled'
  )
  ON CONFLICT (signature) DO NOTHING;

  SELECT *
    INTO v_existing
    FROM sniper.token_trades
   WHERE signature = p_signature;

  IF NOT FOUND
     OR v_existing.mint IS DISTINCT FROM p_mint
     OR v_existing.trader IS DISTINCT FROM p_trader
     OR v_existing.side IS DISTINCT FROM 'sell'
     OR v_existing.token_amount IS DISTINCT FROM p_token_amount
     OR v_existing.sol_amount IS DISTINCT FROM p_sol_amount
     OR v_existing.event_at IS DISTINCT FROM p_event_at THEN
    RETURN pg_catalog.jsonb_build_object(
      'recorded', false,
      'reason', 'signature_conflicts_with_existing_trade_event'
    );
  END IF;

  RETURN pg_catalog.jsonb_build_object(
    'recorded', true,
    'signature', p_signature,
    'source', v_existing.source
  );
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_external_failed_sell_candidates() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_external_failed_sell_candidates() TO service_role;
REVOKE ALL ON FUNCTION public.sniper_live_external_sell_trade_event_record(text,text,text,numeric,numeric,timestamptz) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_external_sell_trade_event_record(text,text,text,numeric,numeric,timestamptz) TO service_role;

NOTIFY pgrst, 'reload schema';
