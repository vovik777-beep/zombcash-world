-- Add rolling 24-hour realized PnL and invested capital to the compact
-- dashboard statistics. Keep the existing 30-day closed-trade scope and
-- valuation safeguards unchanged.
DO $dashboard_last_day_stats$
DECLARE
  v_definition text;
  v_old text;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_live_dashboard_snapshot(bigint)'::regprocedure
  ) INTO v_definition;

  v_old := $old$
      'lastHourInvestedSol', coalesce(sum(coalesce(p.initial_invested_sol, p.invested_sol, 0)) FILTER (
        WHERE p.quote_valuation_pending IS NOT TRUE
          AND p.net_pnl_sol IS NOT NULL
          AND p.closed_at >= pg_catalog.now() - interval '1 hour'
      ), 0),
$old$;
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'dashboard_last_hour_stats_anchor_missing';
  END IF;

  v_definition := pg_catalog.replace(v_definition, v_old, $new$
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
$new$);

  EXECUTE v_definition;
END;
$dashboard_last_day_stats$;
