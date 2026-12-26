-- Preserve the Live dashboard response contract while reducing snapshot work and payload.
-- Closed positions are already served by the authenticated keyset-paginated History RPC.
-- The snapshot remains focused on current positions and compact KPIs.
BEGIN;
SET LOCAL lock_timeout='2s';
SET LOCAL statement_timeout='15s';

DO $dashboard_history_window_optimization$
DECLARE
  v_definition text;
  v_start integer;
  v_recent integer;
  v_end integer;
  v_orders integer;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_live_dashboard_snapshot(bigint)'::regprocedure
  ) INTO v_definition;

  v_start := pg_catalog.strpos(v_definition, 'history_rows AS (');
  IF v_start = 0 THEN
    RAISE EXCEPTION 'dashboard_history_rows_anchor_missing';
  END IF;
  v_recent := pg_catalog.strpos(pg_catalog.substr(v_definition, v_start), 'recent_history AS (');
  IF v_recent = 0 THEN
    RAISE EXCEPTION 'dashboard_recent_history_anchor_missing';
  END IF;
  v_recent := v_recent + v_start - 1;
  v_end := pg_catalog.strpos(pg_catalog.substr(v_definition, v_recent), 'SELECT pg_catalog.jsonb_build_object(');
  IF v_end = 0 THEN
    RAISE EXCEPTION 'dashboard_history_final_select_anchor_missing';
  END IF;
  v_end := v_end + v_recent - 1;

  v_definition := pg_catalog.substr(v_definition, 1, v_start - 1)
    || $history_ctes$
history_window AS (
  SELECT pg_catalog.date_trunc('minute', pg_catalog.now()) - interval '24 hours' AS start_at,
         pg_catalog.date_trunc('minute', pg_catalog.now()) AS end_at
),
history_window_base AS (
  SELECT b.baseline_at, b.baseline_lamports, v.start_at,
         coalesce(sum(t.net_lamports), 0) AS pre_window_delta
  FROM baseline b
  CROSS JOIN wallet w
  CROSS JOIN history_window v
  LEFT JOIN sniper.wallet_transactions t
    ON t.wallet_id = w.id
   AND t.telegram_id = p_telegram_id
   AND t.accounting_status = 'confirmed'
   AND t.net_lamports IS NOT NULL
   AND t.block_time IS NOT NULL
   AND t.block_time > extract(epoch FROM b.baseline_at)
   AND t.block_time <= extract(epoch FROM v.start_at)
  WHERE b.baseline_at <= v.start_at
  GROUP BY b.baseline_at, b.baseline_lamports, v.start_at
),
history_anchor AS (
  SELECT v.start_at AS point_at, 'window_start'::text AS point_type,
         NULL::text AS signature,
         (h.baseline_lamports + h.pre_window_delta) AS balance_lamports,
         (h.baseline_lamports + h.pre_window_delta) AS min_lamports,
         (h.baseline_lamports + h.pre_window_delta) AS max_lamports
  FROM history_window_base h
  CROSS JOIN history_window v
),
history_window_rows AS (
  SELECT b.baseline_at AS point_at, 0::bigint AS delta_lamports,
         'baseline'::text AS point_type, NULL::text AS signature
  FROM baseline b
  CROSS JOIN history_window v
  WHERE b.baseline_at > v.start_at
    AND b.baseline_at <= pg_catalog.now()
  UNION ALL
  SELECT pg_catalog.to_timestamp(t.block_time), t.net_lamports,
         'transaction'::text, t.signature
  FROM sniper.wallet_transactions t
  JOIN wallet w ON w.id = t.wallet_id
  CROSS JOIN baseline b
  CROSS JOIN history_window v
  WHERE t.telegram_id = p_telegram_id
    AND t.accounting_status = 'confirmed'
    AND t.net_lamports IS NOT NULL
    AND t.block_time IS NOT NULL
    AND t.block_time > extract(epoch FROM greatest(b.baseline_at, v.start_at))
    AND t.block_time <= extract(epoch FROM pg_catalog.now())
),
history_balances AS (
  SELECT h.point_at, h.point_type, h.signature,
         b.baseline_lamports + coalesce(wb.pre_window_delta, 0)
         + sum(h.delta_lamports) OVER (
             ORDER BY h.point_at,
                      CASE WHEN h.point_type = 'baseline' THEN 0 ELSE 1 END,
                      coalesce(h.signature, '')
             ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
           ) AS balance_lamports
  FROM history_window_rows h
  CROSS JOIN baseline b
  LEFT JOIN history_window_base wb ON true
),
history_bucket_rows AS (
  SELECT h.*, pg_catalog.date_bin(interval '5 minutes', h.point_at, timestamptz '2000-01-01 00:00:00+00') AS bucket_at
  FROM history_balances h
  CROSS JOIN history_window v
  WHERE h.point_at > v.start_at AND h.point_at <= pg_catalog.now()
),
history_buckets AS (
  SELECT DISTINCT ON (bucket_at) point_at, point_type, signature, balance_lamports,
    min(balance_lamports) OVER (PARTITION BY bucket_at) AS min_lamports,
    max(balance_lamports) OVER (PARTITION BY bucket_at) AS max_lamports
  FROM history_bucket_rows
  ORDER BY bucket_at, point_at DESC, point_type DESC, coalesce(signature, '') DESC
),
recent_history AS (
  SELECT * FROM history_anchor
  UNION ALL
  SELECT * FROM history_buckets
)
$history_ctes$
    || pg_catalog.substr(v_definition, v_end);

  -- The dashboard renderer only reads fill.orderId to determine whether an
  -- order has a reconciled fill. Keep that contract, not the full fill payload.
  v_orders := pg_catalog.strpos(v_definition, '''orders'',');
  IF v_orders = 0 THEN
    RAISE EXCEPTION 'dashboard_orders_projection_anchor_missing';
  END IF;
  v_start := pg_catalog.strpos(pg_catalog.substr(v_definition, v_orders), '''fills'',');
  IF v_start = 0 THEN
    RAISE EXCEPTION 'dashboard_fills_projection_anchor_missing';
  END IF;
  v_start := v_start + v_orders - 1;
  v_end := pg_catalog.strpos(pg_catalog.substr(v_definition, v_start), '''quoteReceipts'',');
  IF v_end = 0 THEN
    RAISE EXCEPTION 'dashboard_quote_receipts_projection_anchor_missing';
  END IF;
  v_end := v_end + v_start - 1;

  v_definition := pg_catalog.substr(v_definition, 1, v_start - 1)
    || $fill_projection$
'fills',
  coalesce((
    SELECT pg_catalog.jsonb_agg(
      pg_catalog.jsonb_build_object('orderId', q.order_id)
      ORDER BY q.block_time DESC
    )
    FROM (
      SELECT f.order_id, f.block_time
      FROM sniper.live_order_fills f
      JOIN wallet w ON w.id = f.wallet_id
      WHERE f.telegram_id = p_telegram_id
      ORDER BY f.block_time DESC
      LIMIT 200
    ) q
  ), '[]'::jsonb),
  $fill_projection$
    || pg_catalog.substr(v_definition, v_end);

  EXECUTE v_definition;
END;
$dashboard_history_window_optimization$;

NOTIFY pgrst, 'reload schema';
COMMIT;
