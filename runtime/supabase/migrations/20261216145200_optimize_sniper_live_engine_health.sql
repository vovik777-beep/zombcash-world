-- Keep the Live database preflight cheap. The previous implementation
-- repeatedly scanned information_schema and deparsed large function bodies
-- by repeatedly deparsing full function definitions on every worker readiness cycle.
CREATE OR REPLACE FUNCTION public.sniper_live_engine_health()
RETURNS jsonb
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path TO ''
AS $function$
WITH function_sources AS (
  SELECT
    (
      SELECT p.prosrc
      FROM pg_catalog.pg_proc p
      WHERE p.oid = pg_catalog.to_regprocedure(
        'public.sniper_live_position_mark(text,numeric,timestamptz)'
      )
    ) AS live_position_mark,
    (
      SELECT p.prosrc
      FROM pg_catalog.pg_proc p
      WHERE p.oid = pg_catalog.to_regprocedure(
        'public.sniper_live_open_positions()'
      )
    ) AS live_open_positions,
    (
      SELECT p.prosrc
      FROM pg_catalog.pg_proc p
      WHERE p.oid = pg_catalog.to_regprocedure(
        'public.sniper_paper_engine_process(text)'
      )
    ) AS paper_engine_process,
    (
      SELECT p.prosrc
      FROM pg_catalog.pg_proc p
      WHERE p.oid = pg_catalog.to_regprocedure(
        'public.sniper_live_entry_candidates()'
      )
    ) AS live_entry_candidates
),
checks AS (
  SELECT
    (pg_catalog.to_regclass('sniper.live_order_fills') IS NOT NULL) AS fill_ledger,
    EXISTS (
      SELECT 1
      FROM pg_catalog.pg_attribute a
      JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
      JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
      WHERE n.nspname = 'sniper' AND c.relname = 'live_orders'
        AND a.attname = 'wallet_id' AND a.attnum > 0
        AND NOT a.attisdropped AND a.attnotnull
    ) AS wallet_bound_orders,
    EXISTS (
      SELECT 1
      FROM pg_catalog.pg_attribute a
      JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
      JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
      WHERE n.nspname = 'sniper' AND c.relname = 'positions'
        AND a.attname = 'initial_invested_sol' AND a.attnum > 0
        AND NOT a.attisdropped
    ) AS cost_basis,
    EXISTS (
      SELECT 1
      FROM pg_catalog.pg_attribute a
      JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
      JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
      WHERE n.nspname = 'sniper' AND c.relname = 'positions'
        AND a.attname = 'last_movement_at' AND a.attnum > 0
        AND NOT a.attisdropped
    ) AS movement_tracking,
    (pg_catalog.to_regprocedure('public.sniper_live_order_prepare(bigint,uuid,text,text,numeric,text)') IS NOT NULL) AS order_prepare,
    (pg_catalog.to_regprocedure('public.sniper_live_order_transition(uuid,text,text,text,bigint)') IS NOT NULL) AS order_transition,
    (pg_catalog.to_regprocedure('public.sniper_live_order_wallet_secret(uuid)') IS NOT NULL) AS order_wallet_secret,
    (pg_catalog.to_regprocedure('public.sniper_live_position_apply_fill(uuid,numeric,numeric,numeric,bigint,timestamptz)') IS NOT NULL) AS fill_accounting,
    (pg_catalog.to_regprocedure('public.sniper_live_position_mark(text,numeric,timestamptz)') IS NOT NULL) AS price_marking,
    (pg_catalog.to_regprocedure('public.sniper_live_unfilled_confirmed_orders()') IS NOT NULL) AS fill_reconciliation,
    (pg_catalog.to_regprocedure('public.sniper_live_unknown_orders()') IS NOT NULL) AS unknown_order_reconciliation,
    (pg_catalog.to_regprocedure('public.sniper_live_entry_candidates()') IS NOT NULL) AS entry_candidates,
    (pg_catalog.to_regprocedure('public.sniper_live_open_positions()') IS NOT NULL) AS exit_monitoring,
    (pg_catalog.to_regprocedure('public.sniper_live_exit_retry_allowed(uuid,integer)') IS NOT NULL) AS exit_retry,
    (pg_catalog.to_regprocedure('public.sniper_live_position_note_exit_attempt(uuid,uuid)') IS NOT NULL) AS exit_attempt_recording,
    (
      EXISTS (
        SELECT 1
        FROM pg_catalog.pg_attribute a
        JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'sniper' AND c.relname = 'positions'
          AND a.attname = 'peak_net_pnl_pct' AND a.attnum > 0
          AND NOT a.attisdropped
      )
      AND EXISTS (
        SELECT 1
        FROM pg_catalog.pg_attribute a
        JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'sniper' AND c.relname = 'paper_positions'
          AND a.attname = 'peak_net_pnl_pct' AND a.attnum > 0
          AND NOT a.attisdropped
      )
      AND pg_catalog.to_regprocedure('public.sniper_adaptive_trailing_distance(numeric)') IS NOT NULL
      AND pg_catalog.strpos(coalesce(fs.live_position_mark, ''), 'peak_net_pnl_pct') > 0
      AND pg_catalog.strpos(coalesce(fs.live_open_positions, ''), 'trailing_distance_pct') > 0
      AND pg_catalog.strpos(coalesce(fs.paper_engine_process, ''), 'trailing_stop') > 0
    ) AS trailing_exit_tracking,
    (
      pg_catalog.strpos(coalesce(fs.paper_engine_process, ''), 'min_buy_count') > 0
      AND pg_catalog.strpos(coalesce(fs.live_entry_candidates, ''), 'first_buy_sol') > 0
      AND pg_catalog.strpos(coalesce(fs.live_entry_candidates, ''), 'first_buy_at') > 0
    ) AS entry_buy_count_filter,
    (
      pg_catalog.strpos(coalesce(fs.paper_engine_process, ''), 'require_socials') > 0
      AND pg_catalog.strpos(coalesce(fs.live_entry_candidates, ''), 'require_socials') > 0
    ) AS entry_social_filter
  FROM function_sources fs
)
SELECT pg_catalog.jsonb_build_object(
  'ready',
  fill_ledger AND wallet_bound_orders AND cost_basis AND movement_tracking
    AND order_prepare AND order_transition AND order_wallet_secret AND fill_accounting
    AND price_marking AND fill_reconciliation AND unknown_order_reconciliation
    AND entry_candidates AND exit_monitoring AND exit_retry AND exit_attempt_recording
    AND entry_buy_count_filter AND entry_social_filter AND trailing_exit_tracking,
  'checks', pg_catalog.to_jsonb(checks)
)
FROM checks;
$function$;
