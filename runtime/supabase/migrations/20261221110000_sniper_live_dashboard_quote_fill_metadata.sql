-- Keep economic trade PnL separate from confirmed native-SOL cash flows.
-- Wallet net lamports already include transaction fees: do not deduct them twice.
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
position_quote_assets AS (
  SELECT f.position_id, f.quote_mint, f.quote_decimals,
         sum(f.quote_amount) AS quote_amount,
         coalesce(max(nullif(l.token_symbol, '')), 'UNKNOWN') AS quote_symbol
    FROM sniper.live_order_fills f
    LEFT JOIN LATERAL (
      SELECT l.token_symbol
        FROM sniper.launches l
       WHERE l.mint = f.quote_mint
       ORDER BY l.event_at DESC NULLS LAST
       LIMIT 1
    ) l ON true
   WHERE f.telegram_id = p_telegram_id
     AND f.quote_mint IS NOT NULL
   GROUP BY f.position_id, f.quote_mint, f.quote_decimals
),
closed_wallet_flow AS MATERIALIZED (
  SELECT p.id AS position_id,
         count(*) AS fill_count, count(wt.net_lamports) AS matched_count,
         count(*) FILTER (WHERE f.side='buy') AS buy_count,
         count(*) FILTER (WHERE f.side='sell') AS sell_count,
         count(*) FILTER (WHERE f.quote_mint IS NOT NULL) AS quote_count,
         sum(-wt.net_lamports::numeric) FILTER (WHERE f.side='buy') / 1000000000 AS buy_debit_sol,
         sum(wt.net_lamports::numeric) FILTER (WHERE f.side='sell') / 1000000000 AS sell_credit_sol,
         sum(wt.net_lamports::numeric) / 1000000000 AS net_sol
    FROM sniper.positions p
    JOIN wallet w ON w.id=p.wallet_id
    JOIN sniper.live_order_fills f ON f.position_id=p.id AND f.telegram_id=p.telegram_id AND f.wallet_id=p.wallet_id
    LEFT JOIN sniper.live_orders o ON o.id=f.order_id AND o.telegram_id=f.telegram_id AND o.wallet_id=f.wallet_id
    LEFT JOIN sniper.live_orders_archive a ON a.id=f.order_id AND a.telegram_id=f.telegram_id AND a.wallet_id=f.wallet_id AND o.id IS NULL
    LEFT JOIN sniper.wallet_transactions wt ON wt.wallet_id=f.wallet_id AND wt.telegram_id=f.telegram_id
      AND wt.signature=coalesce(o.signature,a.signature) AND wt.accounting_status='confirmed'
   WHERE p.telegram_id=p_telegram_id AND p.status='closed' AND p.opened_at>=pg_catalog.now()-interval '30 days'
   GROUP BY p.id
),
cash_flow AS (
 SELECT *, (fill_count=matched_count AND buy_count>0 AND sell_count>0 AND quote_count=0) AS complete
 FROM closed_wallet_flow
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
      'entryStrategy', CASE WHEN dr.order_id IS NOT NULL THEN 'dex' ELSE NULL END,
      'lastMovementAt', p.last_movement_at, 'dexIdleExitSeconds', CASE WHEN dr.order_id IS NOT NULL THEN coalesce(ds.idle_exit_seconds,60) ELSE NULL END,
      'quantity', p.quantity, 'investedSol', p.invested_sol,
      'initialInvestedSol', p.initial_invested_sol,
      'realizedProceedsSol', p.realized_proceeds_sol,
      'expectedExitSol', p.expected_exit_sol,
      'lastMarkPrice', p.last_mark_price, 'grossPnlSol', p.gross_pnl_sol,
      'totalFeesSol', p.total_fees_sol, 'netPnlSol', p.net_pnl_sol,
      'netPnlPct', p.net_pnl_pct,
      'quoteValuationPending', p.quote_valuation_pending,
      'quoteAssets', coalesce((
        SELECT pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
          'symbol', qa.quote_symbol,
          'mint', qa.quote_mint,
          'amount', qa.quote_amount,
          'decimals', qa.quote_decimals
        ) ORDER BY qa.quote_symbol, qa.quote_mint)
        FROM position_quote_assets qa
        WHERE qa.position_id = p.id
      ), '[]'::jsonb),
      'walletCashReconciled', CASE WHEN p.status='closed' THEN coalesce(cf.complete,false) ELSE NULL END,
      'walletBuyDebitSol', CASE WHEN cf.complete THEN cf.buy_debit_sol ELSE NULL END,
      'walletSellCreditSol', CASE WHEN cf.complete THEN cf.sell_credit_sol ELSE NULL END,
      'walletPnlSol', CASE WHEN cf.complete THEN cf.net_sol ELSE NULL END,
      'walletPnlPct', CASE WHEN cf.complete AND cf.buy_debit_sol>0 THEN cf.net_sol/cf.buy_debit_sol*100 ELSE NULL END,
      'walletCashFillCount', cf.fill_count, 'walletCashMatchedCount', cf.matched_count,
      'openedAt', p.opened_at,
      'closedAt', p.closed_at, 'lastMarkAt', p.last_mark_at
    ) ORDER BY p.opened_at DESC)
    FROM sniper.positions p
    JOIN wallet w ON w.id = p.wallet_id
    LEFT JOIN sniper.dex_entry_orders dr ON dr.order_id=p.entry_order_id AND dr.telegram_id=p.telegram_id
    LEFT JOIN sniper.dex_live_settings ds ON ds.telegram_id=p.telegram_id
    LEFT JOIN cash_flow cf ON cf.position_id=p.id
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
      'entryStrategy', q.entry_strategy,
      'createdAt', q.created_at, 'confirmedAt', q.confirmed_at,
      'fillReconciledAt', q.fill_reconciled_at,
      'walletNetChangeSol', CASE WHEN q.net_lamports IS NULL THEN NULL ELSE q.net_lamports::numeric / 1000000000 END,
      'walletFeeSol', CASE WHEN q.fee_lamports IS NULL THEN NULL ELSE q.fee_lamports::numeric / 1000000000 END
    ) ORDER BY q.created_at DESC)
    FROM (
      SELECT o.*, l.token_symbol, l.token_name, wt.net_lamports, wt.fee_lamports,
        CASE WHEN EXISTS(SELECT 1 FROM sniper.dex_entry_orders dr WHERE dr.order_id=o.id AND dr.telegram_id=o.telegram_id)
          OR EXISTS(SELECT 1 FROM sniper.positions dp JOIN sniper.dex_entry_orders dr ON dr.order_id=dp.entry_order_id WHERE dp.telegram_id=o.telegram_id AND (dp.last_exit_order_id=o.id OR EXISTS(SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id AND f.position_id=dp.id)))
          THEN 'dex' ELSE NULL END AS entry_strategy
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
      'entryStrategy', q.entry_strategy,
      'solAmount', q.sol_amount, 'feeSol', q.fee_sol,
      'priceSol', q.price_sol, 'quoteMint', q.quote_mint,
      'quoteSymbol', q.quote_symbol,
      'quoteAmount', q.quote_amount, 'quoteDecimals', q.quote_decimals,
      'blockTime', q.block_time,
      'signature', q.signature
    ) ORDER BY q.block_time DESC)
    FROM (
      SELECT f.order_id, f.position_id, f.mint, f.side, f.token_amount,
             f.sol_amount, f.fee_sol, f.price_sol, f.quote_mint,
             coalesce(nullif(ql.token_symbol, ''), 'UNKNOWN') AS quote_symbol,
             f.quote_amount, f.quote_decimals, f.block_time, o.signature,
             CASE WHEN dr.order_id IS NOT NULL THEN 'dex' ELSE NULL END AS entry_strategy
      FROM sniper.live_order_fills f
      JOIN wallet w ON w.id = f.wallet_id
      LEFT JOIN sniper.live_orders o ON o.id = f.order_id
      LEFT JOIN sniper.positions p ON p.id=f.position_id AND p.telegram_id=f.telegram_id
      LEFT JOIN sniper.dex_entry_orders dr ON dr.order_id=p.entry_order_id AND dr.telegram_id=f.telegram_id
      LEFT JOIN LATERAL (
        SELECT l.token_symbol
          FROM sniper.launches l
         WHERE l.mint = f.quote_mint
         ORDER BY l.event_at DESC NULLS LAST
         LIMIT 1
      ) ql ON true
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