-- Bound dashboard payloads and keep retention maintenance off the hot path.
-- Preserve every open/parked position; bound only historical ledger arrays.

CREATE OR REPLACE FUNCTION public.sniper_live_dashboard_snapshot(p_telegram_id bigint)
RETURNS jsonb
LANGUAGE sql
SECURITY DEFINER
SET search_path = ''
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
),
recent_history AS (
  SELECT *
  FROM history_balances
  ORDER BY point_at DESC, point_type DESC, coalesce(signature, '') DESC
  LIMIT 500
)
SELECT pg_catalog.jsonb_build_object(
  'positions',
  coalesce((
    SELECT pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
      'id', p.id, 'mint', p.mint,
      'symbol', coalesce(p.token_symbol, l.token_symbol),
      'name', coalesce(l.token_name, l.token_symbol),
      'status', p.status, 'entryPrice', p.entry_price,
      'quantity', p.quantity, 'investedSol', p.invested_sol,
      'initialInvestedSol', p.initial_invested_sol,
      'realizedProceedsSol', p.realized_proceeds_sol,
      'expectedExitSol', p.expected_exit_sol,
      'lastMarkPrice', p.last_mark_price, 'grossPnlSol', p.gross_pnl_sol,
      'totalFeesSol', p.total_fees_sol, 'netPnlSol', p.net_pnl_sol,
      'netPnlPct', p.net_pnl_pct, 'openedAt', p.opened_at,
      'closedAt', p.closed_at, 'lastMarkAt', p.last_mark_at
    ) ORDER BY p.opened_at DESC)
    FROM sniper.positions p
    JOIN wallet w ON w.id = p.wallet_id
    LEFT JOIN LATERAL (
      SELECT l.token_name, l.token_symbol
      FROM sniper.launches l
      WHERE l.mint = p.mint
      ORDER BY l.event_at DESC NULLS LAST
      LIMIT 1
    ) l ON true
    WHERE p.telegram_id = p_telegram_id
      AND (p.status IN ('open', 'parked') OR p.opened_at >= pg_catalog.now() - interval '30 days')
  ), '[]'::jsonb),
  'orders',
  coalesce((
    SELECT pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
      'id', q.id, 'mint', q.mint, 'tokenSymbol', coalesce(q.token_symbol, ''),
      'tokenName', coalesce(q.token_name, q.token_symbol),
      'side', q.side, 'amount', q.amount, 'amountUnit', q.amount_unit,
      'status', q.status, 'signature', q.signature, 'errorCode', q.error_code,
      'createdAt', q.created_at, 'confirmedAt', q.confirmed_at,
      'fillReconciledAt', q.fill_reconciled_at,
      'walletNetChangeSol', CASE WHEN q.net_lamports IS NULL THEN NULL ELSE q.net_lamports::numeric / 1000000000 END,
      'walletFeeSol', CASE WHEN q.fee_lamports IS NULL THEN NULL ELSE q.fee_lamports::numeric / 1000000000 END
    ) ORDER BY q.created_at DESC)
    FROM (
      SELECT o.*, l.token_symbol, l.token_name, wt.net_lamports, wt.fee_lamports
      FROM sniper.live_orders o
      JOIN wallet w ON w.id = o.wallet_id
      LEFT JOIN LATERAL (
        SELECT l.token_name, l.token_symbol
        FROM sniper.launches l
        WHERE l.mint = o.mint
        ORDER BY l.event_at DESC NULLS LAST
        LIMIT 1
      ) l ON true
      LEFT JOIN sniper.wallet_transactions wt
        ON wt.telegram_id = o.telegram_id
       AND wt.wallet_id = o.wallet_id
       AND wt.signature = o.signature
      WHERE o.telegram_id = p_telegram_id
      ORDER BY o.created_at DESC
      LIMIT 200
    ) q
  ), '[]'::jsonb),
  'fills',
  coalesce((
    SELECT pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
      'orderId', q.order_id, 'positionId', q.position_id, 'mint', q.mint,
      'side', q.side, 'tokenAmount', q.token_amount,
      'solAmount', q.sol_amount, 'feeSol', q.fee_sol,
      'priceSol', q.price_sol, 'blockTime', q.block_time,
      'signature', q.signature
    ) ORDER BY q.block_time DESC)
    FROM (
      SELECT f.order_id, f.position_id, f.mint, f.side, f.token_amount,
             f.sol_amount, f.fee_sol, f.price_sol, f.block_time, o.signature
      FROM sniper.live_order_fills f
      JOIN wallet w ON w.id = f.wallet_id
      LEFT JOIN sniper.live_orders o ON o.id = f.order_id
      WHERE f.telegram_id = p_telegram_id
      ORDER BY f.block_time DESC
      LIMIT 200
    ) q
  ), '[]'::jsonb),
  'balanceHistory',
  coalesce((
    SELECT pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
      'at', (extract(epoch FROM h.point_at) * 1000)::bigint,
      'value', h.balance_lamports::numeric / 1000000000,
      'type', h.point_type, 'signature', h.signature
    ) ORDER BY h.point_at, h.point_type, coalesce(h.signature, ''))
    FROM recent_history h
  ), '[]'::jsonb),
  'history', (
    SELECT pg_catalog.jsonb_build_object(
      'coverage', 'since_baseline', 'baselineAt', b.baseline_at,
      'baselineSol', b.baseline_lamports::numeric / 1000000000,
      'reconciliationStatus', b.coverage_status
    )
    FROM baseline b
  )
);
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_dashboard_snapshot(bigint) FROM public;
REVOKE ALL ON FUNCTION public.sniper_live_dashboard_snapshot(bigint) FROM anon;
REVOKE ALL ON FUNCTION public.sniper_live_dashboard_snapshot(bigint) FROM authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_dashboard_snapshot(bigint) TO service_role;

-- Keep the 48-hour retention policy, but remove the expensive OFFSET 100000
-- overflow sweep. The age-based batch is bounded and uses received_at ordering.
CREATE OR REPLACE FUNCTION public.sniper_trade_prune(p_batch_size integer DEFAULT 2000)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = ''
AS $function$
DECLARE
  v_batch_size integer := greatest(1, least(coalesce(p_batch_size, 2000), 10000));
  v_stale_deleted integer := 0;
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

  RETURN pg_catalog.jsonb_build_object(
    'ok', true,
    'deleted', v_stale_deleted,
    'stale_deleted', v_stale_deleted,
    'overflow_deleted', 0,
    'batch_size', v_batch_size
  );
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_trade_prune(integer) FROM public;
REVOKE ALL ON FUNCTION public.sniper_trade_prune(integer) FROM anon;
REVOKE ALL ON FUNCTION public.sniper_trade_prune(integer) FROM authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_trade_prune(integer) TO service_role;
