-- Audit and reconcile token balances destroyed outside the bot's SELL/BURN workflow.
-- This RPC is service-role-only and requires a matching, confirmed wallet transaction
-- journal row plus no unresolved SELL operation before closing a tracked position.
CREATE TABLE IF NOT EXISTS sniper.wallet_external_burn_events (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    telegram_id bigint NOT NULL,
    wallet_id uuid NOT NULL,
    position_id uuid REFERENCES sniper.positions(id) ON DELETE RESTRICT,
    mint text NOT NULL,
    signature text NOT NULL,
    chain_slot bigint NOT NULL,
    block_time timestamptz NOT NULL,
    burned_quantity numeric NOT NULL CHECK (burned_quantity > 0),
    tracked_quantity numeric,
    quantity_match boolean,
    source_program text NOT NULL DEFAULT 'Sol Incinerator Safecinerator',
    created_at timestamptz NOT NULL DEFAULT pg_catalog.now(),
    CONSTRAINT wallet_external_burn_events_wallet_signature_mint_key
        UNIQUE (wallet_id, signature, mint)
);

CREATE INDEX IF NOT EXISTS wallet_external_burn_events_user_time_idx
    ON sniper.wallet_external_burn_events (telegram_id, block_time DESC);

ALTER TABLE sniper.wallet_external_burn_events ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE sniper.wallet_external_burn_events FROM PUBLIC, anon, authenticated;
GRANT SELECT ON TABLE sniper.wallet_external_burn_events TO service_role;

CREATE OR REPLACE FUNCTION public.sniper_wallet_external_burn_reconcile(
    p_telegram_id bigint,
    p_wallet_id uuid,
    p_position_id uuid,
    p_mint text,
    p_signature text,
    p_chain_slot bigint,
    p_block_time timestamptz,
    p_burned_quantity numeric
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
    v_position sniper.positions%ROWTYPE;
    v_event_id uuid;
    v_tracked_quantity numeric;
    v_initial_invested numeric;
    v_realized_proceeds numeric;
    v_total_fees numeric;
    v_gross_pnl numeric;
    v_net_pnl numeric;
    v_net_pct numeric;
BEGIN
    IF p_telegram_id IS NULL OR p_wallet_id IS NULL
       OR p_mint IS NULL OR pg_catalog.btrim(p_mint) = ''
       OR p_signature IS NULL OR p_signature = ''
       OR p_chain_slot IS NULL OR p_chain_slot <= 0
       OR p_block_time IS NULL
       OR p_burned_quantity IS NULL OR p_burned_quantity <= 0 THEN
        RETURN pg_catalog.jsonb_build_object('ok', false, 'reason', 'invalid_external_burn_evidence');
    END IF;

    -- The signature must already be journaled for this exact managed wallet and slot.
    IF NOT EXISTS (
        SELECT 1
          FROM sniper.wallet_transactions wt
         WHERE wt.telegram_id = p_telegram_id
           AND wt.wallet_id = p_wallet_id
           AND wt.signature = p_signature
           AND wt.slot = p_chain_slot
           AND wt.block_time = pg_catalog.extract(epoch FROM p_block_time)::bigint
    ) THEN
        RETURN pg_catalog.jsonb_build_object('ok', false, 'reason', 'external_burn_wallet_transaction_mismatch');
    END IF;

    IF EXISTS (
        SELECT 1
          FROM sniper.wallet_external_burn_events e
         WHERE e.wallet_id = p_wallet_id
           AND e.signature = p_signature
           AND e.mint = p_mint
    ) THEN
        SELECT e.id INTO v_event_id
          FROM sniper.wallet_external_burn_events e
         WHERE e.wallet_id = p_wallet_id
           AND e.signature = p_signature
           AND e.mint = p_mint;
        RETURN pg_catalog.jsonb_build_object('ok', true, 'duplicate', true, 'eventId', v_event_id);
    END IF;

    IF p_position_id IS NULL THEN
        IF EXISTS (
            SELECT 1
              FROM sniper.positions p
             WHERE p.telegram_id = p_telegram_id
               AND p.wallet_id = p_wallet_id
               AND p.mint = p_mint
               AND p.status IN ('buy_pending', 'open', 'sell_pending', 'parked', 'closing')
        ) THEN
            RETURN pg_catalog.jsonb_build_object('ok', false, 'reason', 'external_burn_position_id_required');
        END IF;
        INSERT INTO sniper.wallet_external_burn_events (
            telegram_id, wallet_id, position_id, mint, signature, chain_slot,
            block_time, burned_quantity, tracked_quantity, quantity_match
        ) VALUES (
            p_telegram_id, p_wallet_id, NULL, p_mint, p_signature, p_chain_slot,
            p_block_time, p_burned_quantity, NULL, NULL
        )
        RETURNING id INTO v_event_id;
        RETURN pg_catalog.jsonb_build_object('ok', true, 'eventId', v_event_id, 'positionClosed', false);
    END IF;

    SELECT p.*
      INTO v_position
      FROM sniper.positions p
     WHERE p.id = p_position_id
       AND p.telegram_id = p_telegram_id
       AND p.wallet_id = p_wallet_id
       AND p.mint = p_mint
       AND p.status IN ('open', 'parked', 'closing')
       AND p.quantity > 0
     FOR UPDATE;

    IF NOT FOUND THEN
        RETURN pg_catalog.jsonb_build_object('ok', false, 'reason', 'external_burn_position_not_current');
    END IF;

    -- Never close a position while a SELL may still settle or reconcile.
    IF EXISTS (
        SELECT 1
          FROM sniper.live_orders o
         WHERE o.telegram_id = p_telegram_id
           AND o.wallet_id = p_wallet_id
           AND o.mint = p_mint
           AND o.side = 'sell'
           AND (
                o.status IN ('prepared', 'broadcasting', 'submitted', 'unknown')
                OR (
                    o.status = 'confirmed'
                    AND NOT EXISTS (
                        SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id = o.id
                    )
                )
           )
    ) THEN
        RETURN pg_catalog.jsonb_build_object('ok', false, 'reason', 'external_burn_sell_reconciliation_pending');
    END IF;

    v_tracked_quantity := v_position.quantity;
    v_initial_invested := coalesce(v_position.initial_invested_sol, v_position.invested_sol, 0);
    v_realized_proceeds := coalesce(v_position.realized_proceeds_sol, 0);
    v_total_fees := coalesce(v_position.total_fees_sol, 0);
    v_gross_pnl := v_realized_proceeds - v_initial_invested;
    v_net_pnl := v_gross_pnl - v_total_fees;
    v_net_pct := CASE
        WHEN v_initial_invested > 0 THEN (v_net_pnl / v_initial_invested) * 100
        ELSE 0
    END;

    INSERT INTO sniper.wallet_external_burn_events (
        telegram_id, wallet_id, position_id, mint, signature, chain_slot,
        block_time, burned_quantity, tracked_quantity, quantity_match
    ) VALUES (
        p_telegram_id, p_wallet_id, p_position_id, p_mint, p_signature, p_chain_slot,
        p_block_time, p_burned_quantity, v_tracked_quantity,
        p_burned_quantity = v_tracked_quantity
    )
    RETURNING id INTO v_event_id;

    UPDATE sniper.positions
       SET status = 'closed',
           quantity = 0,
           invested_sol = 0,
           expected_exit_sol = 0,
           gross_pnl_sol = v_gross_pnl,
           net_pnl_sol = v_net_pnl,
           net_pnl_pct = v_net_pct,
           closed_at = p_block_time,
           close_reason = 'external_wallet_burn_reconciled',
           updated_at = pg_catalog.now()
     WHERE id = p_position_id
       AND status IN ('open', 'parked', 'closing');

    IF NOT FOUND THEN
        RAISE EXCEPTION 'external_burn_position_close_update_failed';
    END IF;

    RETURN pg_catalog.jsonb_build_object(
        'ok', true,
        'eventId', v_event_id,
        'positionId', p_position_id,
        'mint', p_mint,
        'burnedQuantity', p_burned_quantity,
        'trackedQuantity', v_tracked_quantity,
        'quantityMatch', p_burned_quantity = v_tracked_quantity,
        'positionClosed', true,
        'realizedProceedsSol', v_realized_proceeds,
        'netPnlSol', v_net_pnl,
        'netPnlPct', v_net_pct,
        'closeReason', 'external_wallet_burn_reconciled'
    );
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_wallet_external_burn_reconcile(bigint,uuid,uuid,text,text,bigint,timestamptz,numeric)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_wallet_external_burn_reconcile(bigint,uuid,uuid,text,text,bigint,timestamptz,numeric)
    TO service_role;

NOTIFY pgrst, 'reload schema';
