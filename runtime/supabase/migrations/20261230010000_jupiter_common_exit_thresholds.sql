-- Keep Jupiter execution routing, but inherit SL/TP from the common open-position
-- snapshot. The previous override sourced thresholds from dex_live_settings and
-- silently changed Jupiter exits (e.g. common SL 70% became DEX SL 100%).
-- Expose the position's historical token label to the bounded Live Exit snapshot.
-- The worker uses it only to rank already-idle duplicate-label positions; no exit
-- condition, trading limit, or BUY path is changed.
CREATE OR REPLACE FUNCTION public.sniper_live_auto_exit_positions()
RETURNS jsonb
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $function$
 SELECT coalesce(jsonb_agg(
  to_jsonb(op)
  || jsonb_build_object(
       'token_symbol', p.token_symbol,
       'token_name', p.history_token_name
     )
  || CASE
       WHEN r.order_id IS NOT NULL THEN jsonb_build_object(
         'execution_route','jupiter',
         'idle_exit_seconds',CASE
           WHEN p.last_mark_at BETWEEN pg_catalog.now()-interval '20 seconds'
                                    AND pg_catalog.now()+interval '5 seconds'
           THEN coalesce(d.idle_exit_seconds,300)
           ELSE 0
         END
       )
       WHEN entry.source_attribution->>'execution_route' = 'boost_listing'
         THEN jsonb_build_object('execution_route','boost_listing')
       ELSE '{}'::jsonb
     END
     || jsonb_build_object(
       'last_exit_status',last_order.status,
       'entry_token_amount',entry_fill.token_amount
     )
 ),'[]'::jsonb)
 FROM public.sniper_live_open_positions_v2() op
 JOIN sniper.positions p
   ON p.id=op.position_id
  AND p.telegram_id=op.telegram_id
  AND p.wallet_id=op.wallet_id
 LEFT JOIN sniper.dex_entry_orders r
   ON r.order_id=p.entry_order_id
  AND r.telegram_id=p.telegram_id
  AND r.mint=p.mint
 LEFT JOIN sniper.dex_live_settings d
   ON d.telegram_id=p.telegram_id
 LEFT JOIN sniper.live_orders entry
   ON entry.id=p.entry_order_id
  AND entry.telegram_id=p.telegram_id
  AND entry.wallet_id=p.wallet_id
  AND entry.mint=p.mint
  AND entry.side='buy'
 LEFT JOIN sniper.live_orders last_order
   ON last_order.id=op.last_exit_order_id
  AND last_order.telegram_id=p.telegram_id
  AND last_order.wallet_id=p.wallet_id
  AND last_order.mint=p.mint
  AND last_order.side='sell'
 LEFT JOIN LATERAL (
   SELECT sum(f.token_amount) token_amount
   FROM sniper.live_order_fills f
   WHERE f.order_id=entry.id
     AND f.position_id=p.id
     AND f.side='buy'
 ) entry_fill ON true
 WHERE p.status='open'
   AND p.quantity>0
   AND op.quantity>0
   AND op.enabled IS TRUE
   AND op.mode='live';
$function$;
