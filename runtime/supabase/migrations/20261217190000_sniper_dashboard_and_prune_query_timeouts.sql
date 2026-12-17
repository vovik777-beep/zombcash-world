-- Reduce database pressure from the Live dashboard and bounded trade retention.
-- The dashboard keeps full position state but returns bounded recent order/fill/history
-- collections; cumulative wallet balance calculations still include all confirmed
-- transactions since the reconciliation baseline before the display window is applied.

CREATE INDEX IF NOT EXISTS sniper_token_trades_mint_received_idx
  ON sniper.token_trades (mint, received_at DESC);

CREATE INDEX IF NOT EXISTS sniper_wallet_transactions_user_wallet_time_idx
  ON sniper.wallet_transactions (telegram_id, wallet_id, block_time DESC)
  WHERE accounting_status = 'confirmed';

CREATE INDEX IF NOT EXISTS sniper_live_orders_dashboard_idx
  ON sniper.live_orders (telegram_id, wallet_id, created_at DESC);

CREATE INDEX IF NOT EXISTS sniper_live_order_fills_dashboard_idx
  ON sniper.live_order_fills (telegram_id, wallet_id, block_time DESC);

CREATE OR REPLACE FUNCTION public.sniper_live_dashboard_snapshot(p_telegram_id bigint)
RETURNS jsonb
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $function$
WITH wallet AS (
  SELECT w.id
  FROM sniper.wallets w
  WHERE w.telegram_id = p_telegram_id
    AND w.chain = 'solana'
    AND w.status = 'active'
  ORDER BY w.created_at DESC
  LIMIT 1
),
baseline AS (
  SELECT s.baseline_at, s.baseline_lamports, s.coverage_status
  FROM sniper.wallet_reconciliation_state s
  JOIN wallet w ON w.id = s.wallet_id
  WHERE s.telegram_id = p_telegram_id
),
history_rows AS (
  SELECT b.baseline_at AS point_at, 0::bigint AS delta_lamports,
         'baseline'::text AS point_type, NULL::text AS signature
  FROM baseline b
  UNION ALL
  SELECT pg_catalog.to_timestamp(t.block_time), t.net_lamports,
         'transaction'::text, t.signature
  FROM sniper.wallet_transactions t
  JOIN wallet w ON w.id = t.wallet_id
  CROSS JOIN baseline b
  WHERE t.telegram_id = p_telegram_id
    AND t.accounting_status = 'confirmed'
    AND t.net_lamports IS NOT NULL
    AND t.block_time IS NOT NULL
    AND pg_catalog.to_timestamp(t.block_time) > b.baseline_at
),
history_balances AS (
  SELECT point_at, point_type, signature,
         (SELECT baseline_lamports FROM baseline)
         + sum(delta_lamports) OVER (
             ORDER BY point_at,
                      CASE WHEN point_type = 'baseline' THEN 0 ELSE 1 END,
                      coalesce(signature, '')
             ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
           ) AS balance_lamports
  FROM history_rows
)
SELECT pg_catalog.jsonb_build_object(
  'positions',
  coalesce((
    SELECT pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
      'id', p.id, 'mint', p.mint,
      'symbol', coalesce(p.token_symbol, l.token_symbol),
      'name', coalesce(l.token_name, l.token_symbol),
      'status', p.status,
      'entryPrice', p.entry_price, 'quantity', p.quantity,
      'investedSol', p.invested_sol,
      'initialInvestedSol', p.initial_invested_sol,
      'realizedProceedsSol', p.realized_proceeds_sol,
      'expectedExitSol', p.expected_exit_sol,
      'lastMarkPrice', p.last_mark_price,
      'grossPnlSol', p.gross_pnl_sol, 'totalFeesSol', p.total_fees_sol,
      'netPnlSol', p.net_pnl_sol, 'netPnlPct', p.net_pnl_pct,
      'openedAt', p.opened_at, 'closedAt', p.closed_at,
      'lastMarkAt', p.last_mark_at
    ) ORDER BY p.opened_at DESC)
    FROM sniper.positions p
    JOIN wallet w ON w.id = p.wallet_id
    LEFT JOIN sniper.launches l ON l.mint = p.mint
    WHERE p.telegram_id = p_telegram_id
  ), '[]'::jsonb),
  'orders',
  coalesce((
    SELECT pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
      'id', o.id, 'mint', o.mint,
      'tokenSymbol', coalesce(l.token_symbol, ''),
      'tokenName', coalesce(l.token_name, l.token_symbol),
      'side', o.side, 'amount', o.amount, 'amountUnit', o.amount_unit,
      'status', o.status, 'signature', o.signature, 'errorCode', o.error_code,
      'createdAt', o.created_at, 'confirmedAt', o.confirmed_at,
      'fillReconciledAt', o.fill_reconciled_at,
      'walletNetChangeSol', CASE WHEN wt.net_lamports IS NULL THEN NULL
        ELSE wt.net_lamports::numeric / 1000000000 END,
      'walletFeeSol', CASE WHEN wt.fee_lamports IS NULL THEN NULL
        ELSE wt.fee_lamports::numeric / 1000000000 END
    ) ORDER BY o.created_at DESC)
    FROM (
      SELECT lo.*
      FROM sniper.live_orders lo
      JOIN wallet w ON w.id = lo.wallet_id
      WHERE lo.telegram_id = p_telegram_id
      ORDER BY lo.created_at DESC
      LIMIT 300
    ) o
    LEFT JOIN sniper.launches l ON l.mint = o.mint
    LEFT JOIN sniper.wallet_transactions wt
      ON wt.telegram_id = o.telegram_id
     AND wt.wallet_id = o.wallet_id
     AND wt.signature = o.signature
  ), '[]'::jsonb),
  'fills',
  coalesce((
    SELECT pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
      'orderId', f.order_id, 'positionId', f.position_id,
      'mint', f.mint, 'side', f.side,
      'tokenAmount', f.token_amount, 'solAmount', f.sol_amount,
      'feeSol', f.fee_sol, 'priceSol', f.price_sol,
      'blockTime', f.block_time, 'signature', o.signature
    ) ORDER BY f.block_time DESC)
    FROM (
      SELECT lf.*
      FROM sniper.live_order_fills lf
      JOIN wallet w ON w.id = lf.wallet_id
      WHERE lf.telegram_id = p_telegram_id
      ORDER BY lf.block_time DESC
      LIMIT 300
    ) f
    LEFT JOIN sniper.live_orders o ON o.id = f.order_id
  ), '[]'::jsonb),
  'balanceHistory',
  coalesce((
    SELECT pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
      'at', (extract(epoch FROM h.point_at) * 1000)::bigint,
      'value', h.balance_lamports::numeric / 1000000000,
      'type', h.point_type, 'signature', h.signature
    ) ORDER BY h.point_at, h.point_type, coalesce(h.signature, ''))
    FROM (
      SELECT *
      FROM history_balances
      ORDER BY point_at DESC,
               CASE WHEN point_type = 'baseline' THEN 0 ELSE 1 END DESC,
               coalesce(signature, '') DESC
      LIMIT 500
    ) h
  ), '[]'::jsonb),
  'history', (
    SELECT pg_catalog.jsonb_build_object(
      'coverage', 'since_baseline',
      'baselineAt', b.baseline_at,
      'baselineSol', b.baseline_lamports::numeric / 1000000000,
      'reconciliationStatus', b.coverage_status
    )
    FROM baseline b
  )
);
$function$;

-- The previous overflow cleanup used OFFSET 100000 on every pass. Once the
-- rolling cap was exceeded, this repeatedly scanned and sorted a large prefix.
-- Delete the oldest bounded batch instead; the 48-hour retention pass remains first.
CREATE OR REPLACE FUNCTION public.sniper_trade_prune(p_batch_size integer DEFAULT 2000)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_batch_size integer := greatest(1, least(coalesce(p_batch_size, 2000), 10000));
  v_stale_deleted integer := 0;
  v_overflow_deleted integer := 0;
  v_trade_count bigint := 0;
BEGIN
  WITH victims AS (
    SELECT id
    FROM sniper.token_trades
    WHERE received_at < pg_catalog.now() - interval '48 hours'
    ORDER BY received_at ASC
    LIMIT v_batch_size
  )
  DELETE FROM sniper.token_trades t
  USING victims v
  WHERE t.id = v.id;
  GET DIAGNOSTICS v_stale_deleted = ROW_COUNT;

  IF v_stale_deleted = 0 THEN
    SELECT count(*) INTO v_trade_count FROM sniper.token_trades;
    IF v_trade_count > 100000 THEN
      WITH victims AS (
        SELECT id
        FROM sniper.token_trades
        ORDER BY received_at ASC
        LIMIT least(v_batch_size, (v_trade_count - 100000)::integer)
      )
      DELETE FROM sniper.token_trades t
      USING victims v
      WHERE t.id = v.id;
      GET DIAGNOSTICS v_overflow_deleted = ROW_COUNT;
    END IF;
  END IF;

  RETURN pg_catalog.jsonb_build_object(
    'ok', true,
    'deleted', v_stale_deleted + v_overflow_deleted,
    'stale_deleted', v_stale_deleted,
    'overflow_deleted', v_overflow_deleted,
    'batch_size', v_batch_size
  );
END;
$function$;
