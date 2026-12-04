CREATE OR REPLACE FUNCTION public.sniper_live_engine_health()
RETURNS jsonb
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path TO ''
AS $function$
  WITH checks AS (
    SELECT
      (pg_catalog.to_regclass('sniper.live_order_fills') IS NOT NULL) AS fill_ledger,
      EXISTS(SELECT 1 FROM information_schema.columns WHERE table_schema='sniper' AND table_name='live_orders' AND column_name='wallet_id' AND is_nullable='NO') AS wallet_bound_orders,
      EXISTS(SELECT 1 FROM information_schema.columns WHERE table_schema='sniper' AND table_name='positions' AND column_name='initial_invested_sol') AS cost_basis,
      EXISTS(SELECT 1 FROM information_schema.columns WHERE table_schema='sniper' AND table_name='positions' AND column_name='last_movement_at') AS movement_tracking,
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
        EXISTS(SELECT 1 FROM information_schema.columns WHERE table_schema='sniper' AND table_name='positions' AND column_name='peak_net_pnl_pct')
        AND EXISTS(SELECT 1 FROM information_schema.columns WHERE table_schema='sniper' AND table_name='paper_positions' AND column_name='peak_net_pnl_pct')
        AND pg_catalog.to_regprocedure('public.sniper_adaptive_trailing_distance(numeric)') IS NOT NULL
        AND pg_catalog.strpos(pg_catalog.pg_get_functiondef('public.sniper_live_position_mark(text,numeric,timestamptz)'::regprocedure),'peak_net_pnl_pct') > 0
        AND pg_catalog.strpos(pg_catalog.pg_get_functiondef('public.sniper_live_open_positions()'::regprocedure),'trailing_distance_pct') > 0
        AND pg_catalog.strpos(pg_catalog.pg_get_functiondef('public.sniper_paper_engine_process(text)'::regprocedure),'trailing_stop') > 0
      ) AS trailing_exit_tracking,
      (
        pg_catalog.strpos(pg_catalog.pg_get_functiondef('public.sniper_paper_engine_process(text)'::regprocedure),'min_buy_count') > 0
        AND (
          pg_catalog.strpos(pg_catalog.pg_get_functiondef('public.sniper_live_entry_candidates()'::regprocedure),'min_buy_count') > 0
          OR (
            pg_catalog.strpos(pg_catalog.pg_get_functiondef('public.sniper_live_entry_candidates()'::regprocedure),'buy_count') > 0
            AND pg_catalog.strpos(pg_catalog.pg_get_functiondef('public.sniper_live_entry_candidates()'::regprocedure),'distinct_buyers') > 0
          )
        )
      ) AS entry_buy_count_filter,
      (
        pg_catalog.strpos(pg_catalog.pg_get_functiondef('public.sniper_paper_engine_process(text)'::regprocedure),'require_socials') > 0
        AND pg_catalog.strpos(pg_catalog.pg_get_functiondef('public.sniper_live_entry_candidates()'::regprocedure),'require_socials') > 0
      ) AS entry_social_filter
  )
  SELECT pg_catalog.jsonb_build_object(
    'ready', fill_ledger AND wallet_bound_orders AND cost_basis AND movement_tracking
      AND order_prepare AND order_transition AND order_wallet_secret AND fill_accounting
      AND price_marking AND fill_reconciliation AND unknown_order_reconciliation AND entry_candidates AND exit_monitoring
      AND exit_retry AND exit_attempt_recording AND entry_buy_count_filter AND entry_social_filter
      AND trailing_exit_tracking,
    'checks', pg_catalog.to_jsonb(checks)
  )
  FROM checks;
$function$;
