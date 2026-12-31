-- Bounded external wallet reconciliation, including parked residuals. No transaction broadcast.
ALTER TABLE sniper.positions ADD COLUMN IF NOT EXISTS external_balance_checked_at timestamptz;

CREATE OR REPLACE FUNCTION public.sniper_live_external_sell_balance_mismatch_candidates()
 RETURNS TABLE(position_id uuid, telegram_id bigint, wallet_id uuid, mint text, public_key text, expected_quantity numeric, opened_at timestamp with time zone, events jsonb, known_order_signatures jsonb, reconciled_signatures jsonb)
 LANGUAGE sql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
  WITH eligible AS MATERIALIZED (
    SELECT p.id, p.status, p.external_balance_checked_at, p.opened_at
      FROM sniper.positions p
      JOIN sniper.wallets w ON w.id=p.wallet_id AND w.telegram_id=p.telegram_id
        AND w.chain='solana' AND w.status='active'
     WHERE p.status IN ('open','parked') AND p.quantity>0
       AND p.opened_at <= pg_catalog.now()-interval '15 seconds'
       AND (p.external_balance_checked_at IS NULL OR
            p.external_balance_checked_at < pg_catalog.now()-CASE WHEN p.status='open' THEN interval '60 seconds' ELSE interval '5 minutes' END)
       AND NOT EXISTS (
         SELECT 1 FROM sniper.positions other
          WHERE other.wallet_id=p.wallet_id AND other.mint=p.mint AND other.id<>p.id
            AND other.status IN ('open','parked','buy_pending','sell_pending')
       )
       AND NOT EXISTS (
         SELECT 1 FROM sniper.live_orders o WHERE o.wallet_id=p.wallet_id AND o.mint=p.mint
           AND (o.status IN ('prepared','broadcasting','submitted','unknown')
                OR (o.status='confirmed' AND NOT EXISTS (SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id)))
       )
  ), chosen AS (
    (SELECT id, 0 AS priority FROM eligible WHERE status='open'
      ORDER BY external_balance_checked_at NULLS FIRST, opened_at, id LIMIT 3)
    UNION ALL
    (SELECT id, 1 AS priority FROM eligible WHERE status='parked'
      ORDER BY external_balance_checked_at NULLS FIRST, opened_at, id LIMIT 1)
  )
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
    FROM chosen c JOIN sniper.positions p ON p.id=c.id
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
   ORDER BY c.priority, p.external_balance_checked_at NULLS FIRST, p.opened_at, p.id;
$function$;


CREATE OR REPLACE FUNCTION public.sniper_live_position_apply_external_partial_sell_fills(p_position_id uuid, p_expected_quantity numeric, p_verified_wallet_balance numeric, p_fills jsonb)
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
     OR v_position.status NOT IN ('open','parked')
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

  IF EXISTS (
    SELECT 1 FROM sniper.positions other
     WHERE other.wallet_id=v_position.wallet_id AND other.mint=v_position.mint
       AND other.id<>v_position.id AND other.status IN ('open','parked','buy_pending','sell_pending')
  ) THEN
    RETURN pg_catalog.jsonb_build_object('applied',false,'reason','ambiguous_position_ownership');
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
         status = CASE WHEN v_closed THEN 'closed' ELSE v_position.status END,
         closed_at = CASE WHEN v_closed THEN v_latest_block_time ELSE NULL END,
         close_reason = CASE WHEN v_closed THEN 'external_sell_fill_reconciled' ELSE v_position.close_reason END,
         updated_at = pg_catalog.now()
   WHERE id = v_position.id
     AND status = v_position.status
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
    'status', CASE WHEN v_closed THEN 'closed' ELSE v_position.status END
  );
END;
$function$;


CREATE OR REPLACE FUNCTION public.sniper_live_position_close_external_zero_balance(p_position_id uuid, p_order_id uuid, p_expected_quantity numeric, p_observed_raw_amount numeric, p_observed_decimals integer, p_chain_failure_verified boolean)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE
  v_order sniper.live_orders%rowtype;
  v_position sniper.positions%rowtype;
  v_initial_invested numeric;
  v_realized_proceeds numeric;
  v_total_fees numeric;
  v_gross_pnl numeric;
  v_net_pnl numeric;
  v_net_pct numeric;
  v_lock_telegram_id bigint;
  v_lock_wallet_id uuid;
  v_lock_mint text;
BEGIN
  IF p_position_id IS NULL OR p_order_id IS NULL
     OR p_expected_quantity IS NULL OR p_expected_quantity <= 0
     OR p_observed_raw_amount IS DISTINCT FROM 0
     OR p_observed_decimals IS NULL OR p_observed_decimals < 0 OR p_observed_decimals > 18 THEN
    RAISE EXCEPTION 'invalid_external_zero_balance_reconciliation';
  END IF;

  SELECT telegram_id, wallet_id, mint INTO v_lock_telegram_id, v_lock_wallet_id, v_lock_mint
    FROM sniper.positions WHERE id = p_position_id;
  IF NOT FOUND THEN RAISE EXCEPTION 'external_zero_balance_position_identity_missing'; END IF;
  PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(v_lock_telegram_id::text || ':' || v_lock_wallet_id::text || ':' || v_lock_mint, 0));
  SELECT * INTO v_order FROM sniper.live_orders WHERE id = p_order_id FOR UPDATE;
  IF NOT FOUND OR v_order.side <> 'sell' OR v_order.status <> 'failed' THEN
    RAISE EXCEPTION 'external_zero_balance_order_not_failed_sell';
  END IF;
  IF (v_order.signature IS NOT NULL) IS DISTINCT FROM coalesce(p_chain_failure_verified, false) THEN
    RAISE EXCEPTION 'external_zero_balance_chain_proof_mismatch';
  END IF;
  IF EXISTS (SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id = p_order_id) THEN
    RAISE EXCEPTION 'external_zero_balance_order_has_fill';
  END IF;

  SELECT * INTO v_position
  FROM sniper.positions
  WHERE id = p_position_id
  FOR UPDATE;
  IF NOT FOUND THEN RAISE EXCEPTION 'external_zero_balance_position_not_found'; END IF;
  IF v_position.telegram_id IS DISTINCT FROM v_lock_telegram_id OR v_position.wallet_id IS DISTINCT FROM v_lock_wallet_id OR v_position.mint IS DISTINCT FROM v_lock_mint THEN
    RAISE EXCEPTION 'live_position_identity_changed_during_reconciliation';
  END IF;

  IF v_position.status NOT IN ('open','sell_pending')
     OR v_position.telegram_id IS DISTINCT FROM v_order.telegram_id
     OR EXISTS (
       SELECT 1
         FROM sniper.live_orders newer_sell
        WHERE newer_sell.telegram_id = v_position.telegram_id
          AND newer_sell.wallet_id = v_position.wallet_id
          AND newer_sell.mint = v_position.mint
          AND newer_sell.side = 'sell'
          AND newer_sell.created_at > v_order.created_at
     )
     OR v_position.wallet_id IS DISTINCT FROM v_order.wallet_id
     OR v_position.mint IS DISTINCT FROM v_order.mint
     OR v_position.quantity IS DISTINCT FROM p_expected_quantity THEN
    RETURN pg_catalog.jsonb_build_object('closed', false, 'reason', 'position_changed');
  END IF;

  IF EXISTS (
    SELECT 1 FROM sniper.live_orders pending
    WHERE pending.wallet_id = v_position.wallet_id
      AND pending.mint = v_position.mint
      AND pending.id <> p_order_id
      AND pending.status IN ('prepared','broadcasting','submitted','unknown')
  ) THEN
    RETURN pg_catalog.jsonb_build_object('closed', false, 'reason', 'pending_order_exists');
  END IF;

  -- A different confirmed SELL is authoritative evidence of an executed
  -- transaction even if fill parsing/application has not completed yet.
  -- Leave the position intact; the normal fill reconciler owns that update.
  IF EXISTS (
    SELECT 1
    FROM sniper.live_orders confirmed_sell
    WHERE confirmed_sell.telegram_id = v_position.telegram_id
      AND confirmed_sell.wallet_id = v_position.wallet_id
      AND confirmed_sell.mint = v_position.mint
            AND confirmed_sell.id <> p_order_id
      AND confirmed_sell.status = 'confirmed'
      AND confirmed_sell.signature IS NOT NULL
      AND confirmed_sell.signature <> ''
      AND NOT EXISTS (
        SELECT 1
        FROM sniper.live_order_fills f
        WHERE f.order_id = confirmed_sell.id
      )
  ) THEN
    RETURN pg_catalog.jsonb_build_object(
      'closed', false,
      'reason', 'confirmed_sell_fill_pending'
    );
  END IF;

  v_initial_invested := coalesce(v_position.initial_invested_sol, v_position.invested_sol, 0);
  v_realized_proceeds := coalesce(v_position.realized_proceeds_sol, 0);
  v_total_fees := coalesce(v_position.total_fees_sol, 0);
  v_gross_pnl := v_realized_proceeds - v_initial_invested;
  v_net_pnl := v_gross_pnl - v_total_fees;
  v_net_pct := CASE WHEN v_initial_invested > 0
    THEN (v_net_pnl / v_initial_invested) * 100 ELSE 0 END;

  INSERT INTO sniper.position_external_balance_reconciliations (
    position_id, order_id, telegram_id, wallet_id, mint,
    observed_raw_amount, observed_decimals, chain_failure_verified
  ) VALUES (
    v_position.id, v_order.id, v_position.telegram_id, v_position.wallet_id, v_position.mint,
    0, p_observed_decimals, coalesce(p_chain_failure_verified, false)
  )
  ON CONFLICT (position_id, order_id) DO NOTHING;

  UPDATE sniper.positions
  SET status = 'parked',
      parked_at = pg_catalog.now(),
      parked_reason = 'external_zero_balance_pending_chain_reconciliation; accounting_preserved; burn_blocked',
      parked_expected_proceeds_lamports = NULL,
      parked_transaction_fee_lamports = NULL,
      external_balance_checked_at = NULL,
      exit_unavailable_since = NULL,
      exit_unavailable_reason = NULL,
      updated_at = pg_catalog.now()
  WHERE id = v_position.id;

  RETURN pg_catalog.jsonb_build_object(
    'closed', false, 'parked', true, 'positionId', v_position.id,
    'orderId', v_order.id, 'reason', 'external_zero_balance_pending_chain_reconciliation'
  );
END;
$function$;


CREATE OR REPLACE FUNCTION public.sniper_live_external_balance_check_touch(p_position_id uuid)
RETURNS void LANGUAGE sql SECURITY DEFINER SET search_path TO ''
AS $function$
 UPDATE sniper.positions SET external_balance_checked_at=pg_catalog.now()
 WHERE id=p_position_id AND status IN ('open','parked');
$function$;
REVOKE ALL ON FUNCTION public.sniper_live_external_balance_check_touch(uuid) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_external_balance_check_touch(uuid) TO service_role;
REVOKE ALL ON FUNCTION public.sniper_live_external_sell_balance_mismatch_candidates() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_external_sell_balance_mismatch_candidates() TO service_role;
REVOKE ALL ON FUNCTION public.sniper_live_position_apply_external_partial_sell_fills(uuid,numeric,numeric,jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_position_apply_external_partial_sell_fills(uuid,numeric,numeric,jsonb) TO service_role;
REVOKE ALL ON FUNCTION public.sniper_live_position_close_external_zero_balance(uuid,uuid,numeric,numeric,integer,boolean) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_position_close_external_zero_balance(uuid,uuid,numeric,numeric,integer,boolean) TO service_role;

-- Balance-only quarantine: no invented sale, preserve cost and quantity for later fill reconciliation.
CREATE OR REPLACE FUNCTION public.sniper_live_position_quarantine_external_zero(
  p_position_id uuid, p_expected_quantity numeric, p_observed_decimals integer
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $function$
DECLARE v_position sniper.positions%rowtype;
BEGIN
  IF p_position_id IS NULL OR p_expected_quantity IS NULL OR p_expected_quantity<=0
     OR p_observed_decimals IS NULL OR p_observed_decimals NOT BETWEEN 0 AND 18 THEN RETURN false; END IF;
  SELECT * INTO v_position FROM sniper.positions WHERE id=p_position_id;
  IF NOT FOUND THEN RETURN false; END IF;
  PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(
    v_position.telegram_id::text || ':' || v_position.wallet_id::text || ':' || v_position.mint,0));
  SELECT * INTO v_position FROM sniper.positions WHERE id=p_position_id FOR UPDATE;
  IF NOT FOUND OR v_position.status<>'open' OR v_position.quantity IS DISTINCT FROM p_expected_quantity THEN RETURN false; END IF;
  IF EXISTS (SELECT 1 FROM sniper.positions other WHERE other.wallet_id=v_position.wallet_id
      AND other.mint=v_position.mint AND other.id<>v_position.id
      AND other.status IN ('open','parked','buy_pending','sell_pending'))
    OR EXISTS (SELECT 1 FROM sniper.live_orders o WHERE o.wallet_id=v_position.wallet_id AND o.mint=v_position.mint
      AND (o.status IN ('prepared','broadcasting','submitted','unknown')
           OR (o.status='confirmed' AND NOT EXISTS(SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id))))
    THEN RETURN false;
  END IF;
  UPDATE sniper.positions SET status='parked', parked_at=pg_catalog.now(),
    parked_reason='external_zero_balance_pending_chain_reconciliation; accounting_preserved; burn_blocked',
    parked_expected_proceeds_lamports=NULL, parked_transaction_fee_lamports=NULL,
    exit_unavailable_since=NULL, exit_unavailable_reason=NULL, updated_at=pg_catalog.now()
    WHERE id=p_position_id;
  RETURN FOUND;
END;
$function$;
REVOKE ALL ON FUNCTION public.sniper_live_position_quarantine_external_zero(uuid,numeric,integer) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_position_quarantine_external_zero(uuid,numeric,integer) TO service_role;
