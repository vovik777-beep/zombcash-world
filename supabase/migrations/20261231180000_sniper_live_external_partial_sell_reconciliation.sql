-- Reconcile unlinked, confirmed SELL transactions without assuming a full-position exit.
-- The worker must verify each transaction on-chain and prove that the summed token
-- delta exactly equals the current wallet balance reduction before calling the apply RPC.
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '20s';

CREATE TABLE IF NOT EXISTS sniper.position_unlinked_external_sell_fills (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  position_id uuid NOT NULL REFERENCES sniper.positions(id) ON DELETE RESTRICT,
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
  CONSTRAINT position_unlinked_external_sell_fills_wallet_signature_mint_key
    UNIQUE (wallet_id, signature, mint)
);

CREATE INDEX IF NOT EXISTS position_unlinked_external_sell_fills_position_idx
  ON sniper.position_unlinked_external_sell_fills(position_id, event_at DESC);

ALTER TABLE sniper.position_unlinked_external_sell_fills ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE sniper.position_unlinked_external_sell_fills FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT ON TABLE sniper.position_unlinked_external_sell_fills TO service_role;

CREATE OR REPLACE FUNCTION public.sniper_live_external_sell_balance_mismatch_candidates()
RETURNS TABLE(
  position_id uuid,
  telegram_id bigint,
  wallet_id uuid,
  mint text,
  public_key text,
  expected_quantity numeric,
  opened_at timestamptz,
  events jsonb,
  known_order_signatures jsonb,
  reconciled_signatures jsonb
)
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $function$
  SELECT p.id,
         p.telegram_id,
         p.wallet_id,
         p.mint,
         w.public_key,
         p.quantity,
         p.opened_at,
         coalesce(ev.events, '[]'::jsonb),
         coalesce(known.signatures, '[]'::jsonb),
         coalesce(done.signatures, '[]'::jsonb)
    FROM sniper.positions p
    JOIN sniper.wallets w
      ON w.id = p.wallet_id
     AND w.telegram_id = p.telegram_id
     AND w.chain = 'solana'
     AND w.status = 'active'
    LEFT JOIN LATERAL (
      SELECT pg_catalog.jsonb_agg(
               pg_catalog.jsonb_build_object(
                 'signature', e.signature,
                 'token_amount', e.token_amount,
                 'event_at', e.event_at
               )
               ORDER BY e.event_at ASC, e.signature ASC
             ) AS events
        FROM (
          SELECT tt.signature,
                 sum(tt.token_amount) AS token_amount,
                 min(tt.event_at) AS event_at
            FROM sniper.token_trades tt
           WHERE tt.trader = w.public_key
             AND tt.mint = p.mint
             AND tt.side = 'sell'
             AND tt.signature IS NOT NULL
             AND tt.signature <> ''
             AND tt.event_at >= p.opened_at
             AND tt.event_at <= pg_catalog.now() - interval '2 seconds'
             AND NOT EXISTS (
               SELECT 1
                 FROM sniper.live_orders o
                WHERE o.wallet_id = p.wallet_id
                  AND o.mint = p.mint
                  AND o.side = 'sell'
                  AND o.signature = tt.signature
             )
             AND NOT EXISTS (
               SELECT 1
                 FROM sniper.position_unlinked_external_sell_fills x
                WHERE x.wallet_id = p.wallet_id
                  AND x.mint = p.mint
                  AND x.signature = tt.signature
             )
             AND NOT EXISTS (
               SELECT 1
                 FROM sniper.position_external_sell_fills x
                WHERE x.wallet_id = p.wallet_id
                  AND x.mint = p.mint
                  AND x.signature = tt.signature
             )
           GROUP BY tt.signature
        ) e
    ) ev ON true
    LEFT JOIN LATERAL (
      SELECT pg_catalog.jsonb_agg(DISTINCT o.signature)
               FILTER (WHERE o.signature IS NOT NULL) AS signatures
        FROM sniper.live_orders o
       WHERE o.wallet_id = p.wallet_id
         AND o.mint = p.mint
         AND o.side = 'sell'
    ) known ON true
    LEFT JOIN LATERAL (
      SELECT pg_catalog.jsonb_agg(DISTINCT x.signature) AS signatures
        FROM (
          SELECT f.signature
            FROM sniper.position_unlinked_external_sell_fills f
           WHERE f.wallet_id = p.wallet_id AND f.mint = p.mint
          UNION
          SELECT f.signature
            FROM sniper.position_external_sell_fills f
           WHERE f.wallet_id = p.wallet_id AND f.mint = p.mint
        ) x
    ) done ON true
   WHERE p.status = 'open'
     AND p.quantity > 0
     AND (
       ev.events IS NOT NULL
       OR EXISTS (
         SELECT 1
           FROM sniper.live_orders failed
          WHERE failed.telegram_id = p.telegram_id
            AND failed.wallet_id = p.wallet_id
            AND failed.mint = p.mint
            AND failed.side = 'sell'
            AND failed.status = 'failed'
            AND failed.error_code = 'confirmed_sell_chain_failure'
            AND failed.signature IS NOT NULL
            AND failed.signature <> ''
            AND NOT EXISTS (
              SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id = failed.id
            )
       )
     )
     AND NOT EXISTS (
       SELECT 1
         FROM sniper.live_orders pending
        WHERE pending.telegram_id = p.telegram_id
          AND pending.wallet_id = p.wallet_id
          AND pending.mint = p.mint
          AND pending.side = 'sell'
          AND (
            pending.status IN ('prepared', 'broadcasting', 'submitted', 'unknown')
            OR (
              pending.status = 'confirmed'
              AND NOT EXISTS (
                SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id = pending.id
              )
            )
          )
     )
   ORDER BY
     CASE
       WHEN ev.events IS NOT NULL THEN 0
       WHEN EXISTS (
         SELECT 1
           FROM sniper.live_orders failed
          WHERE failed.telegram_id = p.telegram_id
            AND failed.wallet_id = p.wallet_id
            AND failed.mint = p.mint
            AND failed.side = 'sell'
            AND failed.status = 'failed'
            AND failed.error_code = 'confirmed_sell_chain_failure'
            AND failed.signature IS NOT NULL
       ) THEN 1
       ELSE 2
     END,
     p.opened_at ASC
   LIMIT 20;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_live_position_apply_external_partial_sell_fills(
  p_position_id uuid,
  p_expected_quantity numeric,
  p_verified_wallet_balance numeric,
  p_fills jsonb
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_position sniper.positions%rowtype;
  v_lock_telegram_id bigint;
  v_lock_wallet_id uuid;
  v_lock_mint text;
  v_item jsonb;
  v_signature text;
  v_token_amount numeric;
  v_sol_amount numeric;
  v_fee_sol numeric;
  v_chain_slot bigint;
  v_block_time timestamptz;
  v_event_at timestamptz;
  v_total_tokens numeric := 0;
  v_total_sol numeric := 0;
  v_total_fees numeric := 0;
  v_fill_count integer := 0;
  v_allocated_cost numeric;
  v_remaining_invested numeric;
  v_realized_proceeds numeric;
  v_initial_invested numeric;
  v_expected_exit numeric;
  v_gross_pnl numeric;
  v_net_pnl numeric;
  v_net_pct numeric;
  v_closed boolean;
  v_latest_block_time timestamptz;
BEGIN
  IF p_position_id IS NULL
     OR p_expected_quantity IS NULL OR p_expected_quantity <= 0
     OR p_verified_wallet_balance IS NULL OR p_verified_wallet_balance < 0
     OR pg_catalog.jsonb_typeof(p_fills) IS DISTINCT FROM 'array'
     OR pg_catalog.jsonb_array_length(p_fills) < 1
     OR pg_catalog.jsonb_array_length(p_fills) > 20 THEN
    RAISE EXCEPTION 'invalid_external_partial_sell_fill_batch';
  END IF;

  SELECT p.telegram_id, p.wallet_id, p.mint
    INTO v_lock_telegram_id, v_lock_wallet_id, v_lock_mint
    FROM sniper.positions p
   WHERE p.id = p_position_id;
  IF NOT FOUND THEN RAISE EXCEPTION 'external_partial_sell_position_not_found'; END IF;

  PERFORM pg_catalog.pg_advisory_xact_lock(
    pg_catalog.hashtextextended(
      v_lock_telegram_id::text || ':' || v_lock_wallet_id::text || ':' || v_lock_mint,
      0
    )
  );

  SELECT * INTO v_position
    FROM sniper.positions p
   WHERE p.id = p_position_id
   FOR UPDATE;

  IF NOT FOUND
     OR v_position.status <> 'open'
     OR v_position.telegram_id IS DISTINCT FROM v_lock_telegram_id
     OR v_position.wallet_id IS DISTINCT FROM v_lock_wallet_id
     OR v_position.mint IS DISTINCT FROM v_lock_mint
     OR v_position.quantity IS DISTINCT FROM p_expected_quantity
     OR p_verified_wallet_balance >= p_expected_quantity THEN
    RETURN pg_catalog.jsonb_build_object('applied', false, 'reason', 'position_or_balance_changed');
  END IF;

  IF EXISTS (
    SELECT 1
      FROM sniper.live_orders pending
     WHERE pending.telegram_id = v_position.telegram_id
       AND pending.wallet_id = v_position.wallet_id
       AND pending.mint = v_position.mint
       AND pending.side = 'sell'
       AND (
         pending.status IN ('prepared', 'broadcasting', 'submitted', 'unknown')
         OR (
           pending.status = 'confirmed'
           AND NOT EXISTS (
             SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id = pending.id
           )
         )
       )
  ) THEN
    RETURN pg_catalog.jsonb_build_object('applied', false, 'reason', 'pending_sell_order_exists');
  END IF;

  FOR v_item IN SELECT value FROM pg_catalog.jsonb_array_elements(p_fills)
  LOOP
    v_signature := pg_catalog.btrim(coalesce(v_item->>'signature', ''));
    v_token_amount := nullif(v_item->>'token_amount', '')::numeric;
    v_sol_amount := nullif(v_item->>'sol_amount', '')::numeric;
    v_fee_sol := coalesce(nullif(v_item->>'fee_sol', '')::numeric, 0);
    v_chain_slot := nullif(v_item->>'chain_slot', '')::bigint;
    v_block_time := nullif(v_item->>'block_time', '')::timestamptz;
    v_event_at := nullif(v_item->>'event_at', '')::timestamptz;

    IF v_signature !~ '^[1-9A-HJ-NP-Za-km-z]{80,100}$'
       OR v_token_amount IS NULL OR v_token_amount <= 0
       OR v_sol_amount IS NULL OR v_sol_amount <= 0
       OR v_fee_sol < 0
       OR v_chain_slot IS NULL OR v_chain_slot <= 0
       OR v_block_time IS NULL OR v_event_at IS NULL
       OR v_event_at < v_position.opened_at
       OR v_block_time < v_position.opened_at - interval '5 seconds' THEN
      RAISE EXCEPTION 'invalid_external_partial_sell_fill_evidence';
    END IF;

    IF EXISTS (
      SELECT 1 FROM sniper.live_orders o
       WHERE o.signature = v_signature
    ) OR EXISTS (
      SELECT 1 FROM sniper.position_unlinked_external_sell_fills x
       WHERE x.wallet_id = v_position.wallet_id
         AND x.mint = v_position.mint
         AND x.signature = v_signature
    ) OR EXISTS (
      SELECT 1 FROM sniper.position_external_sell_fills x
       WHERE x.wallet_id = v_position.wallet_id
         AND x.mint = v_position.mint
         AND x.signature = v_signature
    ) THEN
      RETURN pg_catalog.jsonb_build_object('applied', false, 'reason', 'external_sell_signature_already_accounted');
    END IF;

    IF EXISTS (
      SELECT 1
        FROM pg_catalog.jsonb_array_elements(p_fills) x(value)
       WHERE x.value->>'signature' = v_signature
       GROUP BY x.value->>'signature'
      HAVING count(*) > 1
    ) THEN
      RAISE EXCEPTION 'duplicate_external_partial_sell_signature';
    END IF;

    v_total_tokens := v_total_tokens + v_token_amount;
    v_total_sol := v_total_sol + v_sol_amount;
    v_total_fees := v_total_fees + v_fee_sol;
    v_latest_block_time := greatest(coalesce(v_latest_block_time, v_block_time), v_block_time);
    v_fill_count := v_fill_count + 1;
  END LOOP;

  IF v_total_tokens <= 0
     OR p_expected_quantity - p_verified_wallet_balance IS DISTINCT FROM v_total_tokens THEN
    RETURN pg_catalog.jsonb_build_object('applied', false, 'reason', 'wallet_balance_delta_mismatch');
  END IF;

  v_allocated_cost := v_position.invested_sol * (v_total_tokens / v_position.quantity);
  v_remaining_invested := greatest(0, v_position.invested_sol - v_allocated_cost);
  v_realized_proceeds := coalesce(v_position.realized_proceeds_sol, 0) + v_total_sol;
  v_initial_invested := coalesce(v_position.initial_invested_sol, v_position.invested_sol);
  v_expected_exit := p_verified_wallet_balance * coalesce(v_position.last_mark_price, v_position.entry_price);
  v_gross_pnl := v_realized_proceeds + v_expected_exit - v_initial_invested;
  v_net_pnl := v_gross_pnl - coalesce(v_position.total_fees_sol, 0) - v_total_fees;
  v_net_pct := CASE
    WHEN v_initial_invested > 0 THEN (v_net_pnl / v_initial_invested) * 100
    ELSE 0
  END;
  v_closed := p_verified_wallet_balance = 0;

  FOR v_item IN SELECT value FROM pg_catalog.jsonb_array_elements(p_fills)
  LOOP
    INSERT INTO sniper.position_unlinked_external_sell_fills (
      position_id, telegram_id, wallet_id, mint, signature,
      token_amount, sol_amount, fee_sol, price_sol, chain_slot, block_time, event_at
    ) VALUES (
      v_position.id, v_position.telegram_id, v_position.wallet_id, v_position.mint,
      v_item->>'signature',
      (v_item->>'token_amount')::numeric,
      (v_item->>'sol_amount')::numeric,
      coalesce((v_item->>'fee_sol')::numeric, 0),
      (v_item->>'sol_amount')::numeric / (v_item->>'token_amount')::numeric,
      (v_item->>'chain_slot')::bigint,
      (v_item->>'block_time')::timestamptz,
      (v_item->>'event_at')::timestamptz
    );
  END LOOP;

  UPDATE sniper.positions
     SET quantity = p_verified_wallet_balance,
         invested_sol = v_remaining_invested,
         realized_proceeds_sol = v_realized_proceeds,
         expected_exit_sol = v_expected_exit,
         gross_pnl_sol = v_gross_pnl,
         total_fees_sol = coalesce(v_position.total_fees_sol, 0) + v_total_fees,
         net_pnl_sol = v_net_pnl,
         net_pnl_pct = v_net_pct,
         status = CASE WHEN v_closed THEN 'closed' ELSE 'open' END,
         closed_at = CASE WHEN v_closed THEN v_latest_block_time ELSE NULL END,
         close_reason = CASE WHEN v_closed THEN 'external_sell_fill_reconciled' ELSE v_position.close_reason END,
         updated_at = pg_catalog.now()
   WHERE id = v_position.id
     AND status = 'open'
     AND quantity = p_expected_quantity;

  IF NOT FOUND THEN RAISE EXCEPTION 'external_partial_sell_position_update_failed'; END IF;

  RETURN pg_catalog.jsonb_build_object(
    'applied', true,
    'positionId', v_position.id,
    'fillCount', v_fill_count,
    'tokenAmount', v_total_tokens,
    'solAmount', v_total_sol,
    'feeSol', v_total_fees,
    'remainingQuantity', p_verified_wallet_balance,
    'status', CASE WHEN v_closed THEN 'closed' ELSE 'open' END
  );
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_external_sell_balance_mismatch_candidates() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_external_sell_balance_mismatch_candidates() TO service_role;
REVOKE ALL ON FUNCTION public.sniper_live_position_apply_external_partial_sell_fills(uuid,numeric,numeric,jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_position_apply_external_partial_sell_fills(uuid,numeric,numeric,jsonb) TO service_role;

NOTIFY pgrst, 'reload schema';
