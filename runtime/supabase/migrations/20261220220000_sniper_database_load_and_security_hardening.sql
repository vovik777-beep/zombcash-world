-- Reduce the two observed hot paths and close unintended SECURITY DEFINER RPC exposure.
-- Keep lock acquisition bounded so index DDL fails fast rather than blocking trade ingestion.
SET LOCAL lock_timeout = '2s';
SET LOCAL statement_timeout = '30s';

-- Dashboard history reads confirmed wallet transactions after the reconciliation
-- baseline and currently sorts/window-aggregates the full range before LIMIT 500.
-- This partial covering index narrows by wallet and time and keeps the history
-- projection available from the index.
CREATE INDEX IF NOT EXISTS wallet_transactions_dashboard_history_cover_idx
    ON sniper.wallet_transactions (wallet_id, telegram_id, block_time DESC, (coalesce(signature, '')) DESC)
    INCLUDE (net_lamports)
    WHERE accounting_status = 'confirmed'
      AND net_lamports IS NOT NULL
      AND block_time IS NOT NULL;

-- Discovery refresh joins active candidates to recent trades by mint/time and
-- groups by trader/side/amount. The existing mint+event_at index does not cover
-- trader or the aggregation payload.
CREATE INDEX IF NOT EXISTS token_trades_mint_event_trader_cover_idx
    ON sniper.token_trades (mint, event_at DESC, trader)
    INCLUDE (side, sol_amount)
    WHERE trader IS NOT NULL AND trader <> '';

-- These are trigger entry points, not public RPC endpoints. Trigger execution
-- does not require granting EXECUTE to API roles. SECURITY INVOKER is sufficient:
-- application writes run as service_role, and database maintenance as postgres.
ALTER FUNCTION public.sniper_block_orders_during_parked_burn() SECURITY INVOKER;
ALTER FUNCTION public.sniper_block_withdrawals_during_parked_burn() SECURITY INVOKER;
REVOKE ALL ON FUNCTION public.sniper_block_orders_during_parked_burn() FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.sniper_block_withdrawals_during_parked_burn() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_block_orders_during_parked_burn() TO service_role;
GRANT EXECUTE ON FUNCTION public.sniper_block_withdrawals_during_parked_burn() TO service_role;

-- pg_stat_statements showed every observed invocation came from service_role.
-- Remove inherited public access while preserving the runtime's cleanup call.
REVOKE ALL ON FUNCTION public.sniper_launch_prune(integer) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_launch_prune(integer) TO service_role;

-- Keep candidate upserts on the ingestion hot path. The old function refreshed
-- all active-candidate trade metrics inline after its 60s throttle; when that
-- expensive aggregate timed out, the transaction rolled back the throttle
-- timestamp and every subsequent ingest batch retried the same failing scan.
CREATE OR REPLACE FUNCTION public.sniper_discovery_ingest_batch(p_rows jsonb)
 RETURNS integer
 LANGUAGE plpgsql
 SET search_path TO 'public', 'sniper', 'pg_temp'
AS $function$
DECLARE
    v_count integer := 0;
BEGIN
    v_count := public.sniper_discovery_upsert_batch(p_rows);
    RETURN v_count;
END;
$function$;

-- Run the aggregate independently of ingest requests. A failed refresh can no
-- longer roll back candidate ingestion or cause every new batch to retry it.
SELECT cron.unschedule(jobid)
  FROM cron.job
 WHERE jobname = 'sniper-discovery-refresh-metrics';
SELECT cron.schedule(
    'sniper-discovery-refresh-metrics',
    '* * * * *',
    'select public.sniper_discovery_refresh_metrics();'
);


-- Improve the two joins used by the dashboard's wallet cash-flow reconciliation.
CREATE INDEX IF NOT EXISTS wallet_transactions_wallet_signature_confirmed_idx
    ON sniper.wallet_transactions (wallet_id, telegram_id, signature)
    INCLUDE (net_lamports, fee_lamports)
    WHERE accounting_status = 'confirmed' AND signature IS NOT NULL;

CREATE INDEX IF NOT EXISTS live_order_fills_position_wallet_cover_idx
    ON sniper.live_order_fills (position_id, telegram_id, wallet_id)
    INCLUDE (order_id, side);

-- Patch the deployed dashboard definition without changing its JSON contract.
-- The old window function sorted and accumulated every transaction since the
-- reconciliation baseline, only to return the newest 500 rows. Fold the older
-- deltas into one scalar, then run the window function over at most 500 rows.
DO $dashboard$
DECLARE
    v_definition text;
    v_old_window text := $old$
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
$old$;
    v_new_window text := $new$
recent_history_rows AS (
  SELECT *
  FROM history_rows
  ORDER BY point_at DESC, point_type DESC, coalesce(signature, '') DESC
  LIMIT 500
),
history_prior AS (
  SELECT coalesce(sum(t.net_lamports), 0) AS prior_delta
  FROM sniper.wallet_transactions t
  JOIN wallet w ON w.id = t.wallet_id
  CROSS JOIN baseline b
  CROSS JOIN LATERAL (
    SELECT r.point_at, r.point_type, r.signature
    FROM recent_history_rows r
    ORDER BY r.point_at,
             CASE WHEN r.point_type = 'baseline' THEN 0 ELSE 1 END,
             coalesce(r.signature, '')
    LIMIT 1
  ) oldest
  WHERE t.telegram_id = p_telegram_id
    AND t.accounting_status = 'confirmed'
    AND t.net_lamports IS NOT NULL
    AND t.block_time IS NOT NULL
    AND t.block_time > extract(epoch FROM b.baseline_at)
    AND oldest.point_type = 'transaction'
    AND (
      t.block_time < extract(epoch FROM oldest.point_at)
      OR (
        t.block_time = extract(epoch FROM oldest.point_at)
        AND coalesce(t.signature, '') < coalesce(oldest.signature, '')
      )
    )
),
history_balances AS (
  SELECT r.point_at, r.point_type, r.signature,
         (SELECT baseline_lamports FROM baseline)
         + h.prior_delta
         + sum(r.delta_lamports) OVER (
             ORDER BY r.point_at,
                      CASE WHEN r.point_type = 'baseline' THEN 0 ELSE 1 END,
                      coalesce(r.signature, '')
             ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
           ) AS balance_lamports
  FROM recent_history_rows r
  CROSS JOIN history_prior h
),
recent_history AS (
  SELECT * FROM history_balances
)
$new$;
BEGIN
    SELECT pg_catalog.pg_get_functiondef(
        'public.sniper_live_dashboard_snapshot(bigint)'::regprocedure
    ) INTO v_definition;

    IF pg_catalog.strpos(v_definition, v_old_window) = 0 THEN
        RAISE EXCEPTION 'Dashboard history window pattern changed; refusing partial optimization';
    END IF;

    v_definition := pg_catalog.replace(v_definition, v_old_window, v_new_window);

    IF pg_catalog.strpos(v_definition,
        'pg_catalog.to_timestamp(t.block_time) > b.baseline_at') > 0 THEN
        v_definition := pg_catalog.replace(
            v_definition,
            'pg_catalog.to_timestamp(t.block_time) > b.baseline_at',
            't.block_time > extract(epoch FROM b.baseline_at)'
        );
    ELSE
        RAISE EXCEPTION 'Dashboard history timestamp predicate changed; refusing partial optimization';
    END IF;

    EXECUTE v_definition;
END;
$dashboard$;


-- Reuse one 15-minute candidate-trade scan for both trade metrics and buyer
-- concentration. Previously token_trades was scanned once for trade_metrics
-- and again for wallet_buys, on every scheduled refresh.
DO $discovery$
DECLARE
    v_definition text;
    v_old text := $old$
  trade_metrics as (
    select
      t.mint,
      count(distinct t.trader) filter (where lower(t.side) in ('buy','b') and t.event_at >= now() - interval '5 minutes')::integer as buyers_5m,
      count(distinct t.trader) filter (where lower(t.side) in ('buy','b') and t.event_at >= now() - interval '15 minutes')::integer as buyers_15m,
      coalesce(sum(t.sol_amount) filter (where lower(t.side) in ('buy','b') and t.event_at >= now() - interval '5 minutes'),0) as buy_sol_5m,
      coalesce(sum(t.sol_amount) filter (where lower(t.side) in ('sell','s') and t.event_at >= now() - interval '5 minutes'),0) as sell_sol_5m,
      max(t.event_at) as last_trade_at
    from sniper.token_trades t join candidate_set c on c.mint=t.mint
    where t.event_at >= now() - interval '15 minutes' and t.trader IS NOT NULL AND t.trader <> ''
    group by t.mint
  ),
  wallet_buys as (
    select t.mint, t.trader, sum(t.sol_amount) as wallet_buy_sol
    from sniper.token_trades t join candidate_set c on c.mint=t.mint
    where lower(t.side) in ('buy','b') and t.event_at >= now() - interval '5 minutes'
      and t.trader IS NOT NULL AND t.trader <> ''
    group by t.mint, t.trader
  ),
$old$;
    v_new text := $new$
  candidate_trades as materialized (
    select t.mint, t.trader, lower(t.side) as side, t.sol_amount, t.event_at
    from sniper.token_trades t
    join candidate_set c on c.mint=t.mint
    where t.event_at >= now() - interval '15 minutes'
      and t.trader IS NOT NULL AND t.trader <> ''
  ),
  trade_metrics as (
    select
      t.mint,
      count(distinct t.trader) filter (where t.side in ('buy','b') and t.event_at >= now() - interval '5 minutes')::integer as buyers_5m,
      count(distinct t.trader) filter (where t.side in ('buy','b'))::integer as buyers_15m,
      coalesce(sum(t.sol_amount) filter (where t.side in ('buy','b') and t.event_at >= now() - interval '5 minutes'),0) as buy_sol_5m,
      coalesce(sum(t.sol_amount) filter (where t.side in ('sell','s') and t.event_at >= now() - interval '5 minutes'),0) as sell_sol_5m,
      max(t.event_at) as last_trade_at
    from candidate_trades t
    group by t.mint
  ),
  wallet_buys as (
    select t.mint, t.trader, sum(t.sol_amount) as wallet_buy_sol
    from candidate_trades t
    where t.side in ('buy','b') and t.event_at >= now() - interval '5 minutes'
    group by t.mint, t.trader
  ),
$old$;
BEGIN
    SELECT pg_catalog.pg_get_functiondef(
        'public.sniper_discovery_refresh_metrics()'::regprocedure
    ) INTO v_definition;

    IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
        RAISE EXCEPTION 'Discovery trade aggregation pattern changed; refusing partial optimization';
    END IF;

    v_definition := pg_catalog.replace(v_definition, v_old, v_new);
    EXECUTE v_definition;
END;
$discovery$;


-- Keep the existing discovery refresh watermark meaningful now that the
-- refresh is scheduled independently of ingestion.
DO $watermark$
DECLARE
    v_definition text;
    v_old text := $old$return v_count;$old$;
    v_new text := $new$
  insert into public.sniper_discovery_state(state_key,last_metrics_refresh_at)
  values ('metrics', now())
  on conflict (state_key) do update
    set last_metrics_refresh_at=excluded.last_metrics_refresh_at,
        updated_at=now();
  return v_count;
$new$;
BEGIN
    SELECT pg_catalog.pg_get_functiondef(
        'public.sniper_discovery_refresh_metrics()'::regprocedure
    ) INTO v_definition;

    IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
        RAISE EXCEPTION 'Discovery refresh watermark insertion point changed';
    END IF;

    v_definition := pg_catalog.replace(v_definition, v_old, v_new);
    EXECUTE v_definition;
END;
$watermark$;


-- Push the dashboard's LIMIT into the wallet transaction scan so the history
-- index can fetch only the newest 500 rows rather than sorting all rows since
-- the reconciliation baseline.
DO $dashboard_limit$
DECLARE
    v_definition text;
    v_old text := $old$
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
    AND t.block_time > extract(epoch FROM b.baseline_at)
),
$old$;
    v_new text := $new$
history_rows AS (
  SELECT b.baseline_at AS point_at, 0::bigint AS delta_lamports,
         'baseline'::text AS point_type, NULL::text AS signature
  FROM baseline b
  UNION ALL
  SELECT pg_catalog.to_timestamp(recent_t.block_time), recent_t.net_lamports,
         'transaction'::text, recent_t.signature
  FROM (
    SELECT t.block_time, t.net_lamports, t.signature
    FROM sniper.wallet_transactions t
    JOIN wallet w ON w.id = t.wallet_id
    CROSS JOIN baseline b
    WHERE t.telegram_id = p_telegram_id
      AND t.accounting_status = 'confirmed'
      AND t.net_lamports IS NOT NULL
      AND t.block_time IS NOT NULL
      AND t.block_time > extract(epoch FROM b.baseline_at)
    ORDER BY t.block_time DESC, coalesce(t.signature, '') DESC
    LIMIT 500
  ) recent_t
),
$new$;
BEGIN
    SELECT pg_catalog.pg_get_functiondef(
        'public.sniper_live_dashboard_snapshot(bigint)'::regprocedure
    ) INTO v_definition;

    IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
        RAISE EXCEPTION 'Dashboard history source pattern changed; refusing partial optimization';
    END IF;

    v_definition := pg_catalog.replace(v_definition, v_old, v_new);
    EXECUTE v_definition;
END;
$dashboard_limit$;
