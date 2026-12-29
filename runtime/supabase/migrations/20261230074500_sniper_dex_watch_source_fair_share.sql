-- Interleave DEX watchlist lanes so a single provider cannot occupy all 12 active subscriptions.
BEGIN;
SET LOCAL lock_timeout='3s';
SET LOCAL statement_timeout='30s';
CREATE OR REPLACE FUNCTION public.sniper_live_dex_discovery_watch_targets()
 RETURNS TABLE(mint text, source_key text)
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
 WITH admissible AS MATERIALIZED (
   SELECT s.telegram_id
   FROM sniper.dex_live_settings opt JOIN sniper.user_settings s USING(telegram_id)
   WHERE opt.enabled AND s.enabled AND s.mode='live' AND s.live_armed
     AND s.live_confirmed_at IS NOT NULL AND s.max_trade_sol>0 AND s.max_trade_sol<=opt.max_lot_sol
     AND EXISTS (SELECT 1 FROM sniper.wallets w WHERE w.telegram_id=s.telegram_id
       AND w.status='active' AND w.custody_mode='managed' AND w.vault_secret_id IS NOT NULL)
     AND (SELECT count(*) FROM sniper.positions p WHERE p.telegram_id=s.telegram_id AND p.status IN ('buy_pending','open','sell_pending'))
       + (SELECT count(*) FROM sniper.live_orders o WHERE o.telegram_id=s.telegram_id AND o.side='buy'
          AND (o.status IN ('prepared','broadcasting','submitted','unknown')
            OR (o.status='confirmed' AND NOT EXISTS(SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id))))
       < sniper.live_effective_open_limit(s.telegram_id,s.max_open_positions)
 )
 SELECT d.mint,d.source_key FROM sniper.dex_discovery_market_candidates() d
 WHERE EXISTS (SELECT 1 FROM admissible a
   WHERE NOT sniper.buy_has_ambiguous_failure(a.telegram_id,d.mint)
     AND sniper.dex_cycle_can_prepare(a.telegram_id,d.mint,coalesce(
       (SELECT max(p.closed_at) FROM sniper.positions p
        WHERE p.telegram_id=a.telegram_id AND p.mint=d.mint AND p.status='closed'),
       'epoch'::timestamptz))
     AND NOT EXISTS (
     SELECT 1 FROM sniper.positions p WHERE p.telegram_id=a.telegram_id AND p.mint=d.mint
       AND p.status IN ('buy_pending','open','sell_pending','parked'))
   AND NOT EXISTS (SELECT 1 FROM sniper.live_orders o WHERE o.telegram_id=a.telegram_id AND o.mint=d.mint
     AND o.side='buy' AND (o.status IN ('prepared','broadcasting','submitted','unknown')
       OR (o.status='confirmed' AND NOT EXISTS(SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id)))))
 ORDER BY
   row_number() OVER (
     PARTITION BY d.source_key
     ORDER BY greatest(coalesce(d.buys_m5,0) - coalesce(d.sells_m5,0),0) DESC,
              coalesce(d.buys_m5,0) DESC,d.observed_at DESC,d.mint
   ),
   CASE WHEN d.source_key IN ('dexscreener_trending_5m','geckoterminal_trending_5m') THEN 0
        WHEN d.source_key='dexscreener_profiles_flow' THEN 1 ELSE 2 END,
   greatest(coalesce(d.buys_m5,0) - coalesce(d.sells_m5,0),0) DESC,
   coalesce(d.buys_m5,0) DESC,
   d.observed_at DESC,d.mint
 LIMIT 48;
$function$;

COMMIT;
