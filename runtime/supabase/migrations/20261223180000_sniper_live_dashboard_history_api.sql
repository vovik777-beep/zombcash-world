-- Keep closed trades out of the frequently refreshed Live snapshot.
-- Expose compact 30-day aggregates for Statistics/strategy tiles and fetch
-- individual closed trades only through the paginated History RPC.
--
-- Patch the deployed dashboard definition in place so source attribution,
-- wallet history, and other current-main fields remain intact.
DO $dashboard_active_history_split$
DECLARE
  v_definition text;
  v_old text;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_live_dashboard_snapshot(bigint)'::regprocedure
  ) INTO v_definition;

  v_old := $old$
    WHERE p.telegram_id = p_telegram_id
      AND (p.status IN ('open', 'parked') OR p.opened_at >= pg_catalog.now() - interval '30 days')
$old$;
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'dashboard_positions_active_history_anchor_missing';
  END IF;
  v_definition := pg_catalog.replace(v_definition, v_old, $new$
    WHERE p.telegram_id = p_telegram_id
      AND p.status IN ('open', 'parked')
$new$);

  v_old := $old$), '[]'::jsonb),
  'orders',$old$;
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'dashboard_closed_stats_anchor_missing';
  END IF;
  v_definition := pg_catalog.replace(v_definition, v_old, $new$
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
      'cashReconciledCount', count(*) FILTER (WHERE cf.complete AND p.quote_valuation_pending IS NOT TRUE AND p.net_pnl_sol IS NOT NULL),
      'cashPnlSol', coalesce(sum(cf.net_sol) FILTER (WHERE cf.complete AND p.quote_valuation_pending IS NOT TRUE AND p.net_pnl_sol IS NOT NULL), 0),
      'cashBuyDebitSol', coalesce(sum(cf.buy_debit_sol) FILTER (WHERE cf.complete AND p.quote_valuation_pending IS NOT TRUE AND p.net_pnl_sol IS NOT NULL), 0),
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
          ),
          'DEX SELECTION', count(*) FILTER (
            WHERE sp.source_attribution ->> 'source_status' IN ('attributed', 'attributed_partial')
              AND coalesce(sp.source_attribution -> 'source_keys', '[]'::jsonb)::text !~* '(smart.?money|wallet.?copy|profitable.?wallet)'
              AND sp.source_attribution ->> 'execution_route' = 'jupiter'
          ),
          'BOOST / LISTING', count(*) FILTER (
            WHERE sp.source_attribution ->> 'source_status' IN ('attributed', 'attributed_partial')
              AND coalesce(sp.source_attribution -> 'source_keys', '[]'::jsonb)::text !~* '(smart.?money|wallet.?copy|profitable.?wallet)'
              AND sp.source_attribution ->> 'execution_route' = 'boost_listing'
          ),
          'TELEGRAM / SOCIAL', count(*) FILTER (
            WHERE sp.source_attribution ->> 'source_status' IN ('attributed', 'attributed_partial')
              AND coalesce(sp.source_attribution -> 'source_keys', '[]'::jsonb)::text !~* '(smart.?money|wallet.?copy|profitable.?wallet)'
              AND coalesce(sp.source_attribution -> 'source_keys', '[]'::jsonb)::text ~* '(telegram|social|twitter|discord|gmgn)'
              AND coalesce(sp.source_attribution ->> 'execution_route', '') NOT IN ('pump', 'jupiter', 'boost_listing')
          ),
          'UNKNOWN', count(*) FILTER (
            WHERE sp.source_attribution ->> 'source_status' IN ('attributed', 'attributed_partial')
              AND coalesce(sp.source_attribution -> 'source_keys', '[]'::jsonb)::text !~* '(smart.?money|wallet.?copy|profitable.?wallet)'
              AND coalesce(sp.source_attribution ->> 'execution_route', '') NOT IN ('pump', 'jupiter', 'boost_listing')
              AND (
                coalesce(sp.source_attribution -> 'source_keys', '[]'::jsonb)::text !~* '(telegram|social|twitter|discord|gmgn)'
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
    JOIN wallet w ON w.id = p.wallet_id
    LEFT JOIN cash_flow cf ON cf.position_id = p.id
    WHERE p.telegram_id = p_telegram_id
      AND p.status = 'closed'
      AND p.opened_at >= pg_catalog.now() - interval '30 days'
  ), 'orders',$new$);

  EXECUTE v_definition;
END;
$dashboard_active_history_split$;

CREATE OR REPLACE FUNCTION public.sniper_live_dashboard_history(
  p_telegram_id bigint,
  p_limit integer DEFAULT 30,
  p_before_closed_at timestamptz DEFAULT NULL,
  p_before_id text DEFAULT NULL
)
RETURNS jsonb
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $history$
WITH wallet AS (
  SELECT w.id
  FROM sniper.wallets w
  WHERE w.telegram_id = p_telegram_id
    AND w.chain = 'solana'
    AND w.status = 'active'
  ORDER BY w.created_at DESC
  LIMIT 1
),
page_rows AS MATERIALIZED (
  SELECT p.*,
         coalesce(p.closed_at, p.opened_at) AS sort_at,
         pg_catalog.row_number() OVER (
           ORDER BY coalesce(p.closed_at, p.opened_at) DESC, p.id::text DESC
         ) AS row_num
  FROM sniper.positions p
  JOIN wallet w ON w.id = p.wallet_id
  WHERE p.telegram_id = p_telegram_id
    AND p.status = 'closed'
    AND (
      p_before_closed_at IS NULL
      OR coalesce(p.closed_at, p.opened_at) < p_before_closed_at
      OR (
        coalesce(p.closed_at, p.opened_at) = p_before_closed_at
        AND p_before_id IS NOT NULL
        AND p.id::text < p_before_id
      )
    )
  ORDER BY coalesce(p.closed_at, p.opened_at) DESC, p.id::text DESC
  LIMIT (LEAST(GREATEST(coalesce(p_limit, 30), 1), 100) + 1)
),
page_items AS (
  SELECT p.row_num, p.sort_at, p.id,
    pg_catalog.jsonb_build_object(
      'id', p.id, 'mint', p.mint,
      'symbol', coalesce(p.token_symbol, l.token_symbol),
      'name', coalesce(l.token_name, l.token_symbol),
      'status', p.status, 'entryPrice', p.entry_price,
      'sourceAttribution', coalesce(p.source_attribution, '{}'::jsonb),
      'entryStrategy', CASE
        WHEN p.source_attribution ->> 'execution_route' = 'jupiter' THEN 'dex'
        WHEN p.source_attribution ->> 'execution_route' = 'pump' THEN 'pump'
        WHEN p.source_attribution ->> 'execution_route' = 'boost_listing' THEN 'boost_listing'
        WHEN dr.order_id IS NOT NULL THEN 'dex'
        ELSE NULL END,
      'lastMovementAt', p.last_movement_at,
      'dexIdleExitSeconds', CASE WHEN dr.order_id IS NOT NULL THEN coalesce(ds.idle_exit_seconds, 60) ELSE NULL END,
      'quantity', p.quantity, 'investedSol', p.invested_sol,
      'initialInvestedSol', p.initial_invested_sol,
      'realizedProceedsSol', p.realized_proceeds_sol,
      'expectedExitSol', p.expected_exit_sol,
      'lastMarkPrice', p.last_mark_price, 'grossPnlSol', p.gross_pnl_sol,
      'totalFeesSol', p.total_fees_sol, 'netPnlSol', p.net_pnl_sol,
      'netPnlPct', p.net_pnl_pct,
      'quoteValuationPending', p.quote_valuation_pending,
      'walletCashReconciled', coalesce(cf.complete, false),
      'walletBuyDebitSol', CASE WHEN cf.complete THEN cf.buy_debit_sol ELSE NULL END,
      'walletSellCreditSol', CASE WHEN cf.complete THEN cf.sell_credit_sol ELSE NULL END,
      'walletPnlSol', CASE WHEN cf.complete THEN cf.net_sol ELSE NULL END,
      'walletPnlPct', CASE WHEN cf.complete AND cf.buy_debit_sol > 0 THEN cf.net_sol / cf.buy_debit_sol * 100 ELSE NULL END,
      'walletCashFillCount', cf.fill_count, 'walletCashMatchedCount', cf.matched_count,
      'openedAt', p.opened_at, 'closedAt', p.closed_at, 'lastMarkAt', p.last_mark_at
    ) AS item
  FROM page_rows p
  LEFT JOIN sniper.dex_entry_orders dr
    ON dr.order_id = p.entry_order_id AND dr.telegram_id = p.telegram_id
  LEFT JOIN sniper.dex_live_settings ds ON ds.telegram_id = p.telegram_id
  LEFT JOIN LATERAL (
    SELECT l.token_name, l.token_symbol
    FROM sniper.launches l
    WHERE l.mint = p.mint
    ORDER BY l.event_at DESC NULLS LAST
    LIMIT 1
  ) l ON true
  LEFT JOIN LATERAL (
    SELECT count(*) AS fill_count,
           count(wt.net_lamports) AS matched_count,
           count(*) FILTER (WHERE f.side = 'buy') AS buy_count,
           count(*) FILTER (WHERE f.side = 'sell') AS sell_count,
           count(*) FILTER (WHERE f.quote_mint IS NOT NULL) AS quote_count,
           sum(-wt.net_lamports::numeric) FILTER (WHERE f.side = 'buy') / 1000000000 AS buy_debit_sol,
           sum(wt.net_lamports::numeric) FILTER (WHERE f.side = 'sell') / 1000000000 AS sell_credit_sol,
           sum(wt.net_lamports::numeric) / 1000000000 AS net_sol,
           (
             count(*) = count(wt.net_lamports)
             AND count(*) FILTER (WHERE f.side = 'buy') > 0
             AND count(*) FILTER (WHERE f.side = 'sell') > 0
             AND count(*) FILTER (WHERE f.quote_mint IS NOT NULL) = 0
           ) AS complete
    FROM sniper.live_order_fills f
    LEFT JOIN sniper.live_orders o
      ON o.id = f.order_id AND o.telegram_id = f.telegram_id AND o.wallet_id = f.wallet_id
    LEFT JOIN sniper.live_orders_archive a
      ON a.id = f.order_id AND a.telegram_id = f.telegram_id AND a.wallet_id = f.wallet_id AND o.id IS NULL
    LEFT JOIN sniper.wallet_transactions wt
      ON wt.wallet_id = f.wallet_id AND wt.telegram_id = f.telegram_id
     AND wt.signature = coalesce(o.signature, a.signature)
     AND wt.accounting_status = 'confirmed'
    WHERE f.position_id = p.id
      AND f.telegram_id = p.telegram_id
      AND f.wallet_id = p.wallet_id
  ) cf ON true
  WHERE p.row_num <= LEAST(GREATEST(coalesce(p_limit, 30), 1), 100)
),
last_item AS (
  SELECT sort_at, id
  FROM page_items
  ORDER BY row_num DESC
  LIMIT 1
),
page_meta AS (
  SELECT EXISTS (
    SELECT 1 FROM page_rows
    WHERE row_num > LEAST(GREATEST(coalesce(p_limit, 30), 1), 100)
  ) AS has_more
)
SELECT pg_catalog.jsonb_build_object(
  'items', coalesce((
    SELECT pg_catalog.jsonb_agg(item ORDER BY row_num)
    FROM page_items
  ), '[]'::jsonb),
  'hasMore', page_meta.has_more,
  'nextCursor', CASE WHEN page_meta.has_more THEN (
    SELECT pg_catalog.jsonb_build_object('closedAt', last_item.sort_at, 'id', last_item.id::text)
    FROM last_item
  ) ELSE NULL END
)
FROM page_meta;
$history$;

REVOKE ALL ON FUNCTION public.sniper_live_dashboard_history(bigint, integer, timestamptz, text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_dashboard_history(bigint, integer, timestamptz, text) TO service_role;
NOTIFY pgrst, 'reload schema';
