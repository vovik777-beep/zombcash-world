-- Sniper tab: lightweight Live snapshot without the Stats/History payload.
-- Keep the existing full dashboard RPC unchanged for Stats, Wallet, and History tabs.
BEGIN;
SET LOCAL lock_timeout='2s';
SET LOCAL statement_timeout='15s';

CREATE OR REPLACE FUNCTION public.sniper_live_dashboard_sniper_snapshot(p_telegram_id bigint)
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
)
SELECT pg_catalog.jsonb_build_object(
  'positions', coalesce((
    SELECT pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
      'id', p.id, 'mint', p.mint,
      'symbol', coalesce(p.token_symbol, l.token_symbol),
      'name', coalesce(l.token_name, l.token_symbol),
      'status', p.status, 'entryPrice', p.entry_price,
      'sourceAttribution', COALESCE(p.source_attribution, '{}'::jsonb),
      'entryStrategy', CASE
        WHEN p.source_attribution ->> 'execution_route' = 'jupiter' THEN 'dex'
        WHEN p.source_attribution ->> 'execution_route' = 'pump' THEN 'pump'
        WHEN p.source_attribution ->> 'execution_route' = 'boost_listing' THEN 'boost_listing'
        WHEN dr.order_id IS NOT NULL THEN 'dex'
        ELSE NULL END,
      'lastMovementAt', p.last_movement_at, 'dexIdleExitSeconds', CASE WHEN dr.order_id IS NOT NULL THEN coalesce(ds.idle_exit_seconds,60) ELSE NULL END,
      'quantity', p.quantity, 'investedSol', p.invested_sol,
      'initialInvestedSol', p.initial_invested_sol,
      'realizedProceedsSol', p.realized_proceeds_sol,
      'expectedExitSol', p.expected_exit_sol,
      'lastMarkPrice', p.last_mark_price, 'grossPnlSol', p.gross_pnl_sol,
      'totalFeesSol', p.total_fees_sol, 'netPnlSol', p.net_pnl_sol,
      'netPnlPct', p.net_pnl_pct,
      'quoteValuationPending', p.quote_valuation_pending,
      'walletCashReconciled', CASE WHEN p.status='closed' THEN p.wallet_cash_reconciled ELSE NULL END,
      'walletBuyDebitSol', CASE WHEN p.status='closed' THEN p.wallet_cash_buy_debit_sol ELSE NULL END,
      'walletSellCreditSol', CASE WHEN p.status='closed' THEN p.wallet_cash_sell_credit_sol ELSE NULL END,
      'walletPnlSol', CASE WHEN p.status='closed' THEN p.wallet_cash_net_sol ELSE NULL END,
      'walletPnlPct', CASE WHEN p.status='closed' THEN p.wallet_cash_pnl_pct ELSE NULL END,
      'walletCashFillCount', CASE WHEN p.status='closed' THEN p.wallet_cash_fill_count ELSE NULL END,
      'walletCashMatchedCount', CASE WHEN p.status='closed' THEN p.wallet_cash_matched_count ELSE NULL END,
      'openedAt', p.opened_at,
      'closedAt', p.closed_at, 'lastMarkAt', p.last_mark_at
    ) ORDER BY p.opened_at DESC)
    FROM sniper.positions p
    JOIN wallet w ON w.id = p.wallet_id
    LEFT JOIN sniper.dex_entry_orders dr ON dr.order_id=p.entry_order_id AND dr.telegram_id=p.telegram_id
    LEFT JOIN sniper.dex_live_settings ds ON ds.telegram_id=p.telegram_id
    LEFT JOIN LATERAL (
      SELECT l.token_name, l.token_symbol
      FROM sniper.launches l
      WHERE l.mint = p.mint
      ORDER BY l.event_at DESC NULLS LAST
      LIMIT 1
    ) l ON true
    WHERE p.telegram_id = p_telegram_id
      AND p.status IN ('open', 'parked')
  
  ), '[]'::jsonb),
  'closedStats', (
    SELECT pg_catalog.jsonb_build_object(
      'closedCount', count(*),
      'valuedCount', count(*) FILTER (
        WHERE p.quote_valuation_pending IS NOT TRUE AND p.net_pnl_sol IS NOT NULL
      ),
      'profitableCount', count(*) FILTER (
        WHERE p.quote_valuation_pending IS NOT TRUE AND p.net_pnl_sol > 0
      ),
      'losingCount', count(*) FILTER (
        WHERE p.quote_valuation_pending IS NOT TRUE AND p.net_pnl_sol < 0
      ),
      'pendingQuoteCount', count(*) FILTER (WHERE p.quote_valuation_pending IS TRUE),
      'realizedPnlSol', coalesce(sum(p.net_pnl_sol) FILTER (
        WHERE p.quote_valuation_pending IS NOT TRUE AND p.net_pnl_sol IS NOT NULL
      ), 0),
      'closedInvestedSol', coalesce(sum(coalesce(p.initial_invested_sol, p.invested_sol, 0)) FILTER (
        WHERE p.quote_valuation_pending IS NOT TRUE AND p.net_pnl_sol IS NOT NULL
      ), 0),
      'cashReconciledCount', count(*) FILTER (WHERE p.wallet_cash_reconciled IS TRUE AND p.quote_valuation_pending IS NOT TRUE AND p.net_pnl_sol IS NOT NULL),
      'cashPnlSol', coalesce(sum(p.wallet_cash_net_sol) FILTER (WHERE p.wallet_cash_reconciled IS TRUE AND p.quote_valuation_pending IS NOT TRUE AND p.net_pnl_sol IS NOT NULL), 0),
      'cashBuyDebitSol', coalesce(sum(p.wallet_cash_buy_debit_sol) FILTER (WHERE p.wallet_cash_reconciled IS TRUE AND p.quote_valuation_pending IS NOT TRUE AND p.net_pnl_sol IS NOT NULL), 0),
      'lastHourPnlSol', coalesce(sum(p.net_pnl_sol) FILTER (
        WHERE p.quote_valuation_pending IS NOT TRUE
          AND p.net_pnl_sol IS NOT NULL
          AND p.closed_at >= pg_catalog.now() - interval '1 hour'
      ), 0),
      'lastHourInvestedSol', coalesce(sum(coalesce(p.initial_invested_sol, p.invested_sol, 0)) FILTER (
        WHERE p.quote_valuation_pending IS NOT TRUE
          AND p.net_pnl_sol IS NOT NULL
          AND p.closed_at >= pg_catalog.now() - interval '1 hour'
      ), 0),
      'lastDayPnlSol', coalesce(sum(p.net_pnl_sol) FILTER (
        WHERE p.quote_valuation_pending IS NOT TRUE
          AND p.net_pnl_sol IS NOT NULL
          AND p.closed_at >= pg_catalog.now() - interval '24 hours'
      ), 0),
      'lastDayInvestedSol', coalesce(sum(coalesce(p.initial_invested_sol, p.invested_sol, 0)) FILTER (
        WHERE p.quote_valuation_pending IS NOT TRUE
          AND p.net_pnl_sol IS NOT NULL
          AND p.closed_at >= pg_catalog.now() - interval '24 hours'
      ), 0),
      'unattributedCount', (
        SELECT count(*)
        FROM sniper.positions sp
        JOIN wallet sw ON sw.id = sp.wallet_id
        WHERE sp.telegram_id = p_telegram_id
          AND (sp.status IN ('open', 'parked') OR sp.opened_at >= pg_catalog.now() - interval '30 days')
          AND coalesce(sp.source_attribution ->> 'source_status', '') NOT IN ('attributed', 'attributed_partial')
      ),
      'strategyCounts', (
        SELECT pg_catalog.jsonb_build_object(
          'NEW LAUNCHES', count(*) FILTER (
            WHERE sp.source_attribution ->> 'source_status' IN ('attributed', 'attributed_partial')
              AND coalesce(sp.source_attribution -> 'source_keys', '[]'::jsonb)::text !~* '(smart.?money|wallet.?copy|profitable.?wallet)'
              AND sp.source_attribution ->> 'execution_route' = 'pump'
              AND coalesce(sp.source_attribution -> 'source_keys', '[]'::jsonb)::text !~* '(telegram:|gmgn_|dex_latest_boost|dex_top_boost|dex_latest_ads)'
          ),
          'DEX SELECTION', count(*) FILTER (
            WHERE sp.source_attribution ->> 'source_status' IN ('attributed', 'attributed_partial')
              AND coalesce(sp.source_attribution -> 'source_keys', '[]'::jsonb)::text !~* '(smart.?money|wallet.?copy|profitable.?wallet)'
              AND sp.source_attribution ->> 'execution_route' = 'jupiter'
              AND coalesce(sp.source_attribution -> 'source_keys', '[]'::jsonb)::text !~* '(telegram:|gmgn_|dex_latest_boost|dex_top_boost|dex_latest_ads)'
          ),
          'BOOST / LISTING', count(*) FILTER (
            WHERE sp.source_attribution ->> 'source_status' IN ('attributed', 'attributed_partial')
              AND coalesce(sp.source_attribution -> 'source_keys', '[]'::jsonb)::text !~* '(smart.?money|wallet.?copy|profitable.?wallet)'
              AND coalesce(sp.source_attribution -> 'source_keys', '[]'::jsonb) ?| ARRAY['dex_latest_boost','dex_top_boost','dex_latest_ads']
          ),
          'TELEGRAM / SOCIAL', count(*) FILTER (
            WHERE sp.source_attribution ->> 'source_status' IN ('attributed', 'attributed_partial')
              AND coalesce(sp.source_attribution -> 'source_keys', '[]'::jsonb)::text !~* '(smart.?money|wallet.?copy|profitable.?wallet)'
              AND coalesce(sp.source_attribution -> 'source_keys', '[]'::jsonb)::text ~* '(telegram:|gmgn_)'
              AND NOT (coalesce(sp.source_attribution -> 'source_keys', '[]'::jsonb) ?| ARRAY['dex_latest_boost','dex_top_boost','dex_latest_ads'])
          ),
          'PRE-LAUNCH', count(*) FILTER (
            WHERE coalesce(sp.source_attribution ->> 'strategy', '') = 'pre_launch_entry'
               OR coalesce(sp.source_attribution ->> 'entry_mode', '') = 'pre_launch'
          ),
          'UNKNOWN', count(*) FILTER (
            WHERE coalesce(sp.source_attribution ->> 'strategy', '') <> 'pre_launch_entry'
              AND coalesce(sp.source_attribution ->> 'entry_mode', '') <> 'pre_launch'
              AND coalesce(sp.source_attribution -> 'source_keys', '[]'::jsonb)::text !~* '(smart.?money|wallet.?copy|profitable.?wallet)'
              AND NOT (
                sp.source_attribution ->> 'source_status' IN ('attributed', 'attributed_partial')
                AND sp.source_attribution ->> 'execution_route' = 'pump'
                AND coalesce(sp.source_attribution -> 'source_keys', '[]'::jsonb)::text !~* '(telegram:|gmgn_|dex_latest_boost|dex_top_boost|dex_latest_ads)'
              )
              AND NOT (
                sp.source_attribution ->> 'source_status' IN ('attributed', 'attributed_partial')
                AND sp.source_attribution ->> 'execution_route' = 'jupiter'
                AND coalesce(sp.source_attribution -> 'source_keys', '[]'::jsonb)::text !~* '(telegram:|gmgn_|dex_latest_boost|dex_top_boost|dex_latest_ads)'
              )
              AND NOT (
                sp.source_attribution ->> 'source_status' IN ('attributed', 'attributed_partial')
                AND coalesce(sp.source_attribution -> 'source_keys', '[]'::jsonb) ?| ARRAY['dex_latest_boost','dex_top_boost','dex_latest_ads']
              )
              AND NOT (
                sp.source_attribution ->> 'source_status' IN ('attributed', 'attributed_partial')
                AND coalesce(sp.source_attribution -> 'source_keys', '[]'::jsonb)::text ~* '(telegram:|gmgn_)'
                AND NOT (coalesce(sp.source_attribution -> 'source_keys', '[]'::jsonb) ?| ARRAY['dex_latest_boost','dex_top_boost','dex_latest_ads'])
              )
          )
        )
        FROM sniper.positions sp
        JOIN wallet sw ON sw.id = sp.wallet_id
        WHERE sp.telegram_id = p_telegram_id
          AND (sp.status IN ('open', 'parked') OR sp.opened_at >= pg_catalog.now() - interval '30 days')
      )
    )
    FROM sniper.positions p
    JOIN wallet w ON w.id = p.wallet_id    WHERE p.telegram_id = p_telegram_id
      AND p.status = 'closed'
      AND p.opened_at >= pg_catalog.now() - interval '30 days'
  ),
  'orders', coalesce((
    SELECT pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
      'id', q.id, 'mint', q.mint,
      'tokenSymbol', coalesce(l.token_symbol, ''),
      'tokenName', coalesce(l.token_name, l.token_symbol),
      'side', q.side, 'amount', q.amount, 'amountUnit', q.amount_unit,
      'status', q.status, 'signature', q.signature,
      'entryStrategy', CASE
        WHEN q.source_attribution ->> 'execution_route' = 'jupiter' THEN 'dex'
        WHEN q.source_attribution ->> 'execution_route' = 'pump' THEN 'pump'
        WHEN q.source_attribution ->> 'execution_route' = 'boost_listing' THEN 'boost_listing'
        ELSE q.entry_strategy END,
      'createdAt', q.created_at,
      'walletNetChangeSol', CASE WHEN wt.net_lamports IS NULL THEN NULL ELSE wt.net_lamports::numeric / 1000000000 END,
      'walletFeeSol', CASE WHEN wt.fee_lamports IS NULL THEN NULL ELSE wt.fee_lamports::numeric / 1000000000 END
    ) ORDER BY q.created_at DESC)
    FROM (
      SELECT o.id, o.mint, o.side, o.amount, o.amount_unit, o.status, o.signature,
             o.created_at, o.wallet_id, o.telegram_id, o.source_attribution,
             CASE
               WHEN EXISTS(SELECT 1 FROM sniper.dex_entry_orders dr WHERE dr.order_id=o.id AND dr.telegram_id=o.telegram_id)
                 OR EXISTS(
                   SELECT 1
                   FROM sniper.positions dp
                   JOIN sniper.dex_entry_orders dr ON dr.order_id=dp.entry_order_id
                   WHERE dp.telegram_id=o.telegram_id
                     AND (dp.last_exit_order_id=o.id OR EXISTS(
                       SELECT 1 FROM sniper.live_order_fills f
                       WHERE f.order_id=o.id AND f.position_id=dp.id
                     ))
                 )
               THEN 'dex' ELSE NULL
             END AS entry_strategy
      FROM sniper.live_orders o
      JOIN wallet w ON w.id = o.wallet_id
      WHERE o.telegram_id = p_telegram_id
        AND (
          o.status IN ('prepared','broadcasting','submitted','unknown')
          OR (
            o.status = 'confirmed'
            AND NOT EXISTS (
              SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id = o.id
            )
          )
        )
      ORDER BY o.created_at DESC
      LIMIT 100
    ) q
    LEFT JOIN LATERAL (
      SELECT l.token_name, l.token_symbol
      FROM sniper.launches l
      WHERE l.mint = q.mint
      ORDER BY l.event_at DESC NULLS LAST
      LIMIT 1
    ) l ON true
    LEFT JOIN sniper.wallet_transactions wt
      ON wt.telegram_id = q.telegram_id
     AND wt.wallet_id = q.wallet_id
     AND wt.signature = q.signature
  ), '[]'::jsonb),
  'fills', '[]'::jsonb
);
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_dashboard_sniper_snapshot(bigint) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_dashboard_sniper_snapshot(bigint) TO service_role;

NOTIFY pgrst, 'reload schema';
COMMIT;
