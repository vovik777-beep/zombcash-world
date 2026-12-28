CREATE OR REPLACE FUNCTION sniper.live_effective_open_limit(p_telegram_id bigint, p_configured integer)
 RETURNS integer
 LANGUAGE sql
 STABLE
 SET search_path TO ''
AS $function$
  WITH recent AS MATERIALIZED (
    SELECT p.net_pnl_sol,p.initial_invested_sol
    FROM sniper.positions p
    WHERE p.telegram_id=p_telegram_id AND p.status='closed'
      AND p.opened_at>=statement_timestamp()-interval '3 hours'
      AND p.closed_at<=statement_timestamp()
      AND p.net_pnl_sol IS NOT NULL AND p.initial_invested_sol>0
    ORDER BY p.opened_at DESC,p.id DESC LIMIT 40
  )
  SELECT CASE
    WHEN count(*)>=20 AND sum(net_pnl_sol) < -0.05*sum(initial_invested_sol)
      THEN least(p_configured,10)
    ELSE p_configured END
  FROM recent;
$function$;
