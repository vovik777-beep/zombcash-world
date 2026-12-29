-- Reconcile a fully verified external SELL that followed a failed full-position SELL.
-- This is accounting-only: no execution settings or transaction submission paths change.
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '20s';

CREATE TABLE IF NOT EXISTS sniper.position_external_sell_fills (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  position_id uuid NOT NULL REFERENCES sniper.positions(id),
  failed_order_id uuid NOT NULL REFERENCES sniper.live_orders(id),
  telegram_id bigint NOT NULL,
  wallet_id uuid NOT NULL,
  mint text NOT NULL,
  signature text NOT NULL,
  token_amount numeric NOT NULL CHECK (token_amount > 0),
  sol_amount numeric NOT NULL CHECK (sol_amount > 0),
  fee_sol numeric NOT NULL DEFAULT 0 CHECK (fee_sol >= 0),
  price_sol numeric NOT NULL CHECK (price_sol > 0),
  chain_slot bigint NOT NULL CHECK (chain_slot > 0),
  block_time timestamptz NOT NULL,
  event_at timestamptz NOT NULL,
  created_at timestamptz NOT NULL DEFAULT pg_catalog.now(),
  UNIQUE (wallet_id, signature, mint)
);

ALTER TABLE sniper.position_external_sell_fills ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE sniper.position_external_sell_fills FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT ON TABLE sniper.position_external_sell_fills TO service_role;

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
    JOIN LATERAL (
      SELECT tt.signature,
             sum(tt.token_amount) AS token_amount,
             min(tt.event_at) AS event_at
        FROM sniper.token_trades tt
       WHERE tt.trader = w.public_key
         AND tt.mint = p.mint
         AND tt.side = 'sell'
         AND tt.signature IS NOT NULL
         AND tt.signature <> ''
         AND tt.event_at IS NOT NULL
         AND tt.event_at >= failed.created_at
         AND tt.event_at <= pg_catalog.now() - interval '2 seconds'
       GROUP BY tt.signature
    ) event ON true
   WHERE p.status = 'open'
     AND p.quantity > 0
     AND event.signature <> failed.signature
     AND event.token_amount = p.quantity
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
       SELECT 1 FROM sniper.live_orders known
        WHERE known.signature = event.signature
     )
     AND NOT EXISTS (
       SELECT 1
         FROM sniper.position_external_sell_fills existing
        WHERE existing.wallet_id = p.wallet_id
          AND existing.signature = event.signature
          AND existing.mint = p.mint
     )
   ORDER BY event.event_at ASC
   LIMIT 20;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_live_position_apply_external_sell_fill(
  p_failed_order_id uuid,
  p_position_id uuid,
  p_expected_quantity numeric,
  p_signature text,
  p_token_amount numeric,
  p_sol_amount numeric,
  p_fee_sol numeric,
  p_chain_slot bigint,
  p_block_time timestamptz,
  p_event_at timestamptz
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_failed_order sniper.live_orders%rowtype;
  v_position sniper.positions%rowtype;
  v_wallet_public_key text;
  v_lock_telegram_id bigint;
  v_lock_wallet_id uuid;
  v_lock_mint text;
  v_existing sniper.position_external_sell_fills%rowtype;
  v_feed_amount numeric;
  v_feed_event_at timestamptz;
  v_realized_proceeds numeric;
  v_initial_invested numeric;
  v_total_fees numeric;
  v_gross_pnl numeric;
  v_net_pnl numeric;
  v_net_pct numeric;
BEGIN
  IF p_failed_order_id IS NULL OR p_position_id IS NULL
     OR p_expected_quantity IS NULL OR p_expected_quantity <= 0
     OR p_signature IS NULL OR p_signature = ''
     OR p_token_amount IS NULL OR p_token_amount <= 0
     OR p_sol_amount IS NULL OR p_sol_amount <= 0
     OR p_fee_sol IS NULL OR p_fee_sol < 0
     OR p_chain_slot IS NULL OR p_chain_slot <= 0
     OR p_block_time IS NULL OR p_event_at IS NULL THEN
    RAISE EXCEPTION 'invalid_external_sell_fill';
  END IF;

  SELECT p.telegram_id, p.wallet_id, p.mint
    INTO v_lock_telegram_id, v_lock_wallet_id, v_lock_mint
    FROM sniper.positions p
   WHERE p.id = p_position_id;
  IF NOT FOUND THEN RAISE EXCEPTION 'external_sell_position_not_found'; END IF;

  PERFORM pg_catalog.pg_advisory_xact_lock(
    pg_catalog.hashtextextended(
      v_lock_telegram_id::text || ':' || v_lock_wallet_id::text || ':' || v_lock_mint,
      0
    )
  );

  SELECT * INTO v_failed_order
    FROM sniper.live_orders
   WHERE id = p_failed_order_id
   FOR UPDATE;
  IF NOT FOUND
     OR EXISTS (
       SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id = v_failed_order.id
     )
     OR v_failed_order.side <> 'sell'
     OR v_failed_order.status <> 'failed'
     OR v_failed_order.error_code IS DISTINCT FROM 'confirmed_sell_chain_failure'
     OR v_failed_order.signature IS NULL
     OR v_failed_order.signature = ''
     OR v_failed_order.amount_unit <> 'token' THEN
    RAISE EXCEPTION 'external_sell_failed_order_not_eligible';
  END IF;

  SELECT * INTO v_position
    FROM sniper.positions
   WHERE id = p_position_id
   FOR UPDATE;
  IF NOT FOUND
     OR v_position.status <> 'open'
     OR v_position.telegram_id IS DISTINCT FROM v_failed_order.telegram_id
     OR v_position.wallet_id IS DISTINCT FROM v_failed_order.wallet_id
     OR v_position.mint IS DISTINCT FROM v_failed_order.mint
     OR v_position.quantity IS DISTINCT FROM p_expected_quantity
     OR v_failed_order.amount IS DISTINCT FROM p_expected_quantity
     OR p_token_amount IS DISTINCT FROM p_expected_quantity
     OR p_event_at < v_failed_order.created_at
     OR p_block_time < v_failed_order.created_at - interval '5 seconds' THEN
    RETURN pg_catalog.jsonb_build_object('applied', false, 'reason', 'position_or_order_changed');
  END IF;

  IF EXISTS (
    SELECT 1
      FROM sniper.live_orders newer
     WHERE newer.telegram_id = v_position.telegram_id
       AND newer.wallet_id = v_position.wallet_id
       AND newer.mint = v_position.mint
       AND newer.side = 'sell'
       AND newer.status = 'failed'
       AND newer.error_code = 'confirmed_sell_chain_failure'
       AND newer.created_at > v_failed_order.created_at
  ) THEN
    RETURN pg_catalog.jsonb_build_object('applied', false, 'reason', 'newer_failed_sell_exists');
  END IF;

  SELECT w.public_key
    INTO v_wallet_public_key
    FROM sniper.wallets w
   WHERE w.id = v_position.wallet_id
     AND w.telegram_id = v_position.telegram_id
     AND w.status = 'active'
     AND w.chain = 'solana';
  IF v_wallet_public_key IS NULL THEN
    RAISE EXCEPTION 'external_sell_wallet_not_active';
  END IF;

  SELECT * INTO v_existing
    FROM sniper.position_external_sell_fills
   WHERE wallet_id = v_position.wallet_id
     AND signature = p_signature
     AND mint = v_position.mint;
  IF FOUND THEN
    RETURN pg_catalog.jsonb_build_object(
      'duplicate', true,
      'positionId', v_existing.position_id,
      'signature', p_signature
    );
  END IF;

  IF EXISTS (
    SELECT 1 FROM sniper.live_orders known
     WHERE known.signature = p_signature
  ) THEN
    RETURN pg_catalog.jsonb_build_object('applied', false, 'reason', 'signature_belongs_to_live_order');
  END IF;

  IF EXISTS (
    SELECT 1
      FROM sniper.live_orders pending
     WHERE pending.telegram_id = v_position.telegram_id
       AND pending.wallet_id = v_position.wallet_id
       AND pending.mint = v_position.mint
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
  ) THEN
    RETURN pg_catalog.jsonb_build_object('applied', false, 'reason', 'pending_order_exists');
  END IF;

  SELECT coalesce(sum(tt.token_amount), 0),
         min(tt.event_at)
    INTO v_feed_amount, v_feed_event_at
    FROM sniper.token_trades tt
   WHERE tt.trader = v_wallet_public_key
     AND tt.mint = v_position.mint
     AND tt.side = 'sell'
     AND tt.signature = p_signature;
  IF v_feed_amount IS DISTINCT FROM p_token_amount
     OR v_feed_event_at IS DISTINCT FROM p_event_at THEN
    RETURN pg_catalog.jsonb_build_object('applied', false, 'reason', 'trade_feed_evidence_mismatch');
  END IF;

  v_realized_proceeds := coalesce(v_position.realized_proceeds_sol, 0) + p_sol_amount;
  v_initial_invested := coalesce(v_position.initial_invested_sol, v_position.invested_sol);
  v_total_fees := coalesce(v_position.total_fees_sol, 0) + p_fee_sol;
  v_gross_pnl := v_realized_proceeds - v_initial_invested;
  v_net_pnl := v_gross_pnl - v_total_fees;
  v_net_pct := CASE
    WHEN v_initial_invested > 0 THEN (v_net_pnl / v_initial_invested) * 100
    ELSE 0
  END;

  INSERT INTO sniper.position_external_sell_fills (
    position_id, failed_order_id, telegram_id, wallet_id, mint, signature,
    token_amount, sol_amount, fee_sol, price_sol, chain_slot, block_time, event_at
  ) VALUES (
    v_position.id, v_failed_order.id, v_position.telegram_id, v_position.wallet_id,
    v_position.mint, p_signature, p_token_amount, p_sol_amount, p_fee_sol,
    p_sol_amount / p_token_amount, p_chain_slot, p_block_time, p_event_at
  );

  UPDATE sniper.positions
     SET quantity = 0,
         invested_sol = 0,
         realized_proceeds_sol = v_realized_proceeds,
         expected_exit_sol = 0,
         gross_pnl_sol = v_gross_pnl,
         total_fees_sol = v_total_fees,
         net_pnl_sol = v_net_pnl,
         net_pnl_pct = v_net_pct,
         status = 'closed',
         closed_at = p_block_time,
         close_reason = 'external_sell_fill_reconciled',
         updated_at = pg_catalog.now()
   WHERE id = v_position.id
     AND status = 'open';

  RETURN pg_catalog.jsonb_build_object(
    'applied', true,
    'positionId', v_position.id,
    'failedOrderId', v_failed_order.id,
    'signature', p_signature,
    'status', 'closed',
    'tokenAmount', p_token_amount,
    'solAmount', p_sol_amount,
    'feeSol', p_fee_sol,
    'realizedProceedsSol', v_realized_proceeds,
    'netPnlSol', v_net_pnl,
    'netPnlPct', v_net_pct
  );
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_external_failed_sell_candidates() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_external_failed_sell_candidates() TO service_role;
REVOKE ALL ON FUNCTION public.sniper_live_position_apply_external_sell_fill(uuid,uuid,numeric,text,numeric,numeric,numeric,bigint,timestamptz,timestamptz) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_position_apply_external_sell_fill(uuid,uuid,numeric,text,numeric,numeric,numeric,bigint,timestamptz,timestamptz) TO service_role;

NOTIFY pgrst, 'reload schema';
