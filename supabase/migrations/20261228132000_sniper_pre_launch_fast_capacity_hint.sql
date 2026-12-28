-- Fast preliminary capacity hint for the bounded Pre-Launch pipeline.
-- The canonical locked order prepare still counts ALL confirmed unfilled buys.
-- Only the speculative admission/claim path limits historical reconciliation
-- to recent confirmed buys; pending, unknown and open positions are always counted.
BEGIN;
SET LOCAL lock_timeout='2s';
SET LOCAL statement_timeout='15s';
CREATE OR REPLACE FUNCTION sniper.pre_launch_admissible_users()
RETURNS TABLE(telegram_id bigint,wallet_id uuid,max_trade_sol numeric,exclude_mayhem boolean,free_slots integer)
LANGUAGE sql STABLE SECURITY INVOKER SET search_path TO ''
AS $function$
WITH z AS MATERIALIZED (
    SELECT u.telegram_id,w.id AS wallet_id,u.max_trade_sol,
           coalesce(u.exclude_mayhem,true) AS exclude_mayhem,
           (u.max_open_positions -
              (SELECT count(*) FROM sniper.positions p
               WHERE p.telegram_id=u.telegram_id AND p.wallet_id=w.id
                 AND p.status IN ('buy_pending','open','sell_pending')) -
              (SELECT count(*) FROM sniper.live_orders o
               WHERE o.telegram_id=u.telegram_id AND o.side='buy'
                 AND o.status IN ('prepared','broadcasting','submitted','unknown')) -
              (SELECT count(*) FROM sniper.live_orders o
               WHERE o.telegram_id=u.telegram_id AND o.side='buy'
                 AND o.status='confirmed'
                 AND o.created_at >= statement_timestamp()-interval '5 minutes'
                 AND NOT EXISTS (SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id))
           )::integer AS free_slots
    FROM sniper.user_settings u
    JOIN LATERAL (
      SELECT w.id FROM sniper.wallets w
      WHERE w.telegram_id=u.telegram_id AND w.status='active'
        AND w.custody_mode='managed' AND w.vault_secret_id IS NOT NULL
      ORDER BY w.created_at DESC LIMIT 1
    ) w ON TRUE
    WHERE u.enabled IS TRUE AND u.mode='live' AND u.live_armed IS TRUE
      AND u.live_confirmed_at IS NOT NULL AND u.max_trade_sol > 0
      AND EXISTS (
        SELECT 1 FROM public.sniper_smart_money_source_settings s
        WHERE s.singleton AND (s.discovery_sources #>> '{pre_launch_entry,enabled}')='true'
      )
  ) SELECT z.telegram_id,z.wallet_id,z.max_trade_sol,z.exclude_mayhem,z.free_slots FROM z WHERE z.free_slots > 0;
$function$;
REVOKE ALL ON FUNCTION sniper.pre_launch_admissible_users() FROM PUBLIC,anon,authenticated;
COMMIT;
