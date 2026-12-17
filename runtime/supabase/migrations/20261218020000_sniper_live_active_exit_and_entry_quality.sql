-- Live-only, opt-in automatic exit snapshot. The manual exit snapshot remains
-- untouched; parked assets can still be inspected and manually exited.
CREATE OR REPLACE FUNCTION public.sniper_live_auto_exit_positions()
RETURNS jsonb
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $function$
  SELECT coalesce(pg_catalog.jsonb_agg(pg_catalog.to_jsonb(op)), '[]'::jsonb)
  FROM public.sniper_live_open_positions_v2() op
  JOIN sniper.positions p ON p.id=op.position_id
    AND p.telegram_id=op.telegram_id AND p.wallet_id=op.wallet_id
  WHERE p.status='open' AND p.quantity>0 AND op.quantity>0;
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_auto_exit_positions() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_auto_exit_positions() TO service_role;

-- Restore enforcement of the existing min_buy_count setting while preserving
-- all first-buy freshness, social, creator, position-capacity and order gates.
-- No user settings are modified by this migration.
CREATE OR REPLACE FUNCTION public.sniper_live_entry_candidates()
RETURNS TABLE(telegram_id bigint,mint text,launch_at timestamp with time zone,entry_at timestamp with time zone,entry_price_sol numeric,entry_trader text,max_trade_sol numeric,max_slippage_bps integer)
LANGUAGE sql SECURITY DEFINER SET search_path TO ''
AS $function$
 SELECT s.telegram_id,l.mint,first_buy.first_buy_at,first_buy.first_buy_at,
        first_buy.first_buy_price,first_buy.first_buy_trader,s.max_trade_sol,s.max_slippage_bps
 FROM sniper.user_settings s
 JOIN sniper.wallets w ON w.telegram_id=s.telegram_id AND w.status='active'
   AND w.custody_mode='managed' AND w.vault_secret_id IS NOT NULL
 JOIN sniper.launches l ON l.received_at>=pg_catalog.now()-interval '24 hours'
   AND l.event_at<=pg_catalog.now()+interval '5 seconds'
 CROSS JOIN LATERAL (
   SELECT t.event_at first_buy_at,t.received_at first_buy_received_at,
          t.price_sol first_buy_price,t.trader first_buy_trader,t.sol_amount first_buy_sol
   FROM sniper.token_trades t
   WHERE t.mint=l.mint AND t.side='buy' AND t.price_sol>0 AND t.sol_amount>=0.001
     AND (l.creator IS NULL OR t.trader IS DISTINCT FROM l.creator)
   ORDER BY t.event_at ASC,t.id ASC LIMIT 1
 ) first_buy
 WHERE s.mode='live' AND s.enabled=true AND s.live_armed=true AND s.live_confirmed_at IS NOT NULL
   AND first_buy.first_buy_at>=pg_catalog.now()-interval '15 seconds'
   AND first_buy.first_buy_received_at>=pg_catalog.now()-interval '15 seconds'
   AND first_buy.first_buy_received_at<=pg_catalog.now()+interval '5 seconds'
   AND first_buy.first_buy_at<=pg_catalog.now()+interval '5 seconds'
   AND first_buy.first_buy_received_at-first_buy.first_buy_at<=interval '5 seconds'
   AND first_buy.first_buy_sol>=0.001
   -- Preserve first-buy mode at min_buy_count=1. When the operator configures a
   -- higher minimum, require that many distinct qualifying non-creator buyers
   -- in the same fresh entry window. One wallet cannot satisfy the count twice.
   AND (
     greatest(1,coalesce(s.min_buy_count,1))=1
     OR (
       SELECT count(DISTINCT t.trader)
       FROM sniper.token_trades t
       WHERE t.mint=l.mint AND t.side='buy' AND t.price_sol>0
         AND t.sol_amount>=0.001 AND t.trader IS NOT NULL
         AND (l.creator IS NULL OR t.trader IS DISTINCT FROM l.creator)
         AND t.event_at>=first_buy.first_buy_at
         AND t.event_at<=pg_catalog.now()+interval '5 seconds'
         AND t.event_at<=first_buy.first_buy_at + pg_catalog.make_interval(secs=>greatest(1,coalesce(s.buy_window_seconds,15)))
         AND t.received_at>=pg_catalog.now()-interval '15 seconds'
         AND t.received_at<=pg_catalog.now()+interval '5 seconds'
         AND t.received_at-t.event_at<=interval '5 seconds'
     ) >= greatest(1,coalesce(s.min_buy_count,1))
   )
   AND (l.creator IS NULL OR first_buy.first_buy_trader IS DISTINCT FROM l.creator)
   AND (NOT s.require_socials OR EXISTS(SELECT 1 FROM sniper.token_social_status ss WHERE ss.mint=l.mint AND ss.has_socials IS TRUE))
   AND NOT EXISTS(SELECT 1 FROM sniper.positions p WHERE p.telegram_id=s.telegram_id AND p.mint=l.mint)
   -- The runtime uses a deterministic first-buy order ID; terminal replays
   -- cannot execute again. Do not keep returning an already attempted mint.
   AND NOT EXISTS(SELECT 1 FROM sniper.live_orders o WHERE o.telegram_id=s.telegram_id AND o.mint=l.mint AND o.side='buy')
   AND (
     (SELECT count(*) FROM sniper.positions p WHERE p.telegram_id=s.telegram_id AND p.status IN ('buy_pending','open','sell_pending'))
     +
     (SELECT count(*) FROM sniper.live_orders o WHERE o.telegram_id=s.telegram_id AND o.side='buy'
       AND (o.status IN ('prepared','broadcasting','submitted','unknown')
         OR (o.status='confirmed' AND NOT EXISTS(SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id))))
   )<s.max_open_positions
   AND NOT (s.creator_policy='first' AND l.creator IS NOT NULL
     AND (SELECT count(*) FROM sniper.launches history WHERE history.creator=l.creator)>1)
   AND NOT (s.creator_policy='repeat' AND (l.creator IS NULL
     OR (SELECT count(*) FROM sniper.launches history WHERE history.creator=l.creator)<=1))
 ORDER BY first_buy.first_buy_at ASC LIMIT 100;
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_entry_candidates() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_entry_candidates() TO service_role;
