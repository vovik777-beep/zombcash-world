-- Patch the deployed dashboard definition in place instead of replacing it
-- with a copied snapshot. This preserves current-main optimizations and fields.
-- Depends on 20261221150000_sniper_end_to_end_source_attribution.
DO $dashboard_source_attribution$
DECLARE
  v_definition text;
  v_old text;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_live_dashboard_snapshot(bigint)'::regprocedure
  ) INTO v_definition;

  -- Positions: add durable attribution and translate execution routes into
  -- the strategy labels consumed by the Website. Preserve legacy DEX detection.
  v_old := $old$
      'status', p.status, 'entryPrice', p.entry_price,
      'entryStrategy', CASE WHEN dr.order_id IS NOT NULL THEN 'dex' ELSE NULL END,
$old$;
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'dashboard_positions_source_anchor_missing';
  END IF;
  v_definition := pg_catalog.replace(v_definition, v_old, $new$
      'status', p.status, 'entryPrice', p.entry_price,
      'sourceAttribution', COALESCE(p.source_attribution, '{}'::jsonb),
      'entryStrategy', CASE
        WHEN p.source_attribution ->> 'execution_route' = 'jupiter' THEN 'dex'
        WHEN p.source_attribution ->> 'execution_route' = 'pump' THEN 'pump'
        WHEN p.source_attribution ->> 'execution_route' = 'boost_listing' THEN 'boost_listing'
        WHEN dr.order_id IS NOT NULL THEN 'dex'
        ELSE NULL END,
$new$);

  -- Orders: o.* already carries source_attribution after the additive column.
  v_old := $old$
      'status', q.status, 'signature', q.signature, 'errorCode', q.error_code,
      'entryStrategy', q.entry_strategy,
$old$;
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'dashboard_orders_source_anchor_missing';
  END IF;
  v_definition := pg_catalog.replace(v_definition, v_old, $new$
      'status', q.status, 'signature', q.signature, 'errorCode', q.error_code,
      'sourceAttribution', COALESCE(q.source_attribution, '{}'::jsonb),
      'entryStrategy', CASE
        WHEN q.source_attribution ->> 'execution_route' = 'jupiter' THEN 'dex'
        WHEN q.source_attribution ->> 'execution_route' = 'pump' THEN 'pump'
        WHEN q.source_attribution ->> 'execution_route' = 'boost_listing' THEN 'boost_listing'
        ELSE q.entry_strategy END,
$new$);

  -- Fills: carry attribution from the associated position without guessing
  -- for historical positions that still have an empty attribution object.
  v_old := $old$
      'side', q.side, 'tokenAmount', q.token_amount,
      'entryStrategy', q.entry_strategy,
$old$;
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'dashboard_fills_source_anchor_missing';
  END IF;
  v_definition := pg_catalog.replace(v_definition, v_old, $new$
      'side', q.side, 'tokenAmount', q.token_amount,
      'sourceAttribution', COALESCE(q.source_attribution, '{}'::jsonb),
      'entryStrategy', CASE
        WHEN q.source_attribution ->> 'execution_route' = 'jupiter' THEN 'dex'
        WHEN q.source_attribution ->> 'execution_route' = 'pump' THEN 'pump'
        WHEN q.source_attribution ->> 'execution_route' = 'boost_listing' THEN 'boost_listing'
        ELSE q.entry_strategy END,
$new$);

  v_old := $old$
             f.quote_amount, f.quote_decimals, f.block_time, o.signature,
             CASE WHEN dr.order_id IS NOT NULL THEN 'dex' ELSE NULL END AS entry_strategy
$old$;
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'dashboard_fills_inner_source_anchor_missing';
  END IF;
  v_definition := pg_catalog.replace(v_definition, v_old, $new$
             f.quote_amount, f.quote_decimals, f.block_time, o.signature,
             p.source_attribution,
             CASE
               WHEN p.source_attribution ->> 'execution_route' = 'jupiter' THEN 'dex'
               WHEN p.source_attribution ->> 'execution_route' = 'pump' THEN 'pump'
               WHEN p.source_attribution ->> 'execution_route' = 'boost_listing' THEN 'boost_listing'
               WHEN dr.order_id IS NOT NULL THEN 'dex'
               ELSE NULL END AS entry_strategy
$new$);

  -- Verify the deployed dashboard still has the history CTE structure
  -- that this targeted patch is designed for. Both the current production
  -- definition and the later bounded-history optimization retain these CTEs.
  IF pg_catalog.strpos(v_definition, 'history_rows AS (') = 0
     OR pg_catalog.strpos(v_definition, 'recent_history AS (') = 0 THEN
    RAISE EXCEPTION 'dashboard_history_shape_unrecognized';
  END IF;

  EXECUTE v_definition;
END;
$dashboard_source_attribution$;

-- Refresh PostgREST after the new attribution RPCs and dashboard JSON contract.
NOTIFY pgrst, 'reload schema';
