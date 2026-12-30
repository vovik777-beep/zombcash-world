-- Durable actual SOL/token high watermark. It is independent of realized P&L.
-- No market-wide collection, new quote requests, or per-sweep aggregation.
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '25s';

ALTER TABLE sniper.positions ADD COLUMN IF NOT EXISTS peak_mark_price numeric;

CREATE OR REPLACE FUNCTION sniper.capture_live_peak_mark_price()
RETURNS trigger
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path TO ''
AS $function$
BEGIN
  IF TG_OP = 'UPDATE' THEN
    NEW.peak_mark_price := greatest(OLD.peak_mark_price, NEW.peak_mark_price);
    IF OLD.last_mark_at IS NOT NULL AND NEW.last_mark_at < OLD.last_mark_at THEN
      RETURN NEW;
    END IF;
  END IF;
  -- Only use an observed, positive finite SOL/token mark during this
  -- position's lifetime. Never derive a watermark from net profit.
  IF NEW.status IN ('open','sell_pending')
     AND NEW.quantity > 0
     AND NEW.last_mark_price > 0
     AND NEW.last_mark_price < 'Infinity'::numeric
     AND NEW.last_mark_at >= coalesce(NEW.opened_at, NEW.created_at)
     AND NEW.last_mark_at <= pg_catalog.now() + interval '5 seconds'
  THEN
    NEW.peak_mark_price := greatest(NEW.peak_mark_price, NEW.last_mark_price);
  END IF;
  RETURN NEW;
END;
$function$;

REVOKE ALL ON FUNCTION sniper.capture_live_peak_mark_price() FROM PUBLIC, anon, authenticated;
CREATE OR REPLACE TRIGGER sniper_live_peak_mark_price
BEFORE INSERT OR UPDATE OF last_mark_price, last_mark_at, peak_mark_price
ON sniper.positions FOR EACH ROW
EXECUTE FUNCTION sniper.capture_live_peak_mark_price();

-- Seed only currently active positions from retained, position-scoped marks.
-- This cannot recover old discarded history. Future accepted marks maintain
-- the peak in the position row, including across partial fills and restarts.
UPDATE sniper.positions p
SET peak_mark_price = greatest(
  p.peak_mark_price,
  CASE WHEN p.last_mark_price > 0 AND p.last_mark_price < 'Infinity'::numeric
         AND p.last_mark_at >= coalesce(p.opened_at,p.created_at)
         AND p.last_mark_at <= pg_catalog.now() + interval '5 seconds'
       THEN p.last_mark_price END,
  (SELECT max(m.price_sol)
   FROM sniper.live_position_price_marks m
   WHERE m.mint=p.mint
     AND m.observed_at >= coalesce(p.opened_at,p.created_at)
     AND m.observed_at <= pg_catalog.now() + interval '5 seconds'
     AND m.price_sol > 0 AND m.price_sol < 'Infinity'::numeric)
)
WHERE p.status IN ('open','sell_pending') AND p.quantity > 0;

-- Both normal and fallback exit snapshots carry the same watermark, also
-- when re-read under the execution lock. Keep the existing ACL and filters.
CREATE OR REPLACE FUNCTION public.sniper_live_all_exit_positions_dex_aware()
 RETURNS jsonb
 LANGUAGE sql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
 SELECT coalesce(jsonb_agg(to_jsonb(op) ||
  CASE WHEN r.order_id IS NOT NULL THEN jsonb_build_object('execution_route','jupiter',
    'take_profit_pct',coalesce(d.take_profit_pct,10),'stop_loss_pct',coalesce(d.stop_loss_pct,50),'idle_exit_seconds',CASE WHEN p.last_mark_at BETWEEN pg_catalog.now()-interval '20 seconds' AND pg_catalog.now()+interval '5 seconds' THEN coalesce(d.idle_exit_seconds,300) ELSE 0 END)
  WHEN entry.source_attribution->>'execution_route' = 'boost_listing' THEN jsonb_build_object('execution_route','boost_listing')
  ELSE '{}'::jsonb END || jsonb_build_object('last_exit_status',last_order.status,'peak_mark_price',p.peak_mark_price,'entry_token_amount',entry_fill.token_amount)),'[]'::jsonb)
 FROM public.sniper_live_open_positions_v2() op
 JOIN sniper.positions p ON p.id=op.position_id AND p.telegram_id=op.telegram_id AND p.wallet_id=op.wallet_id
 LEFT JOIN sniper.dex_entry_orders r ON r.order_id=p.entry_order_id AND r.telegram_id=p.telegram_id AND r.mint=p.mint
 LEFT JOIN sniper.dex_live_settings d ON d.telegram_id=p.telegram_id
 LEFT JOIN sniper.live_orders entry ON entry.id=p.entry_order_id AND entry.telegram_id=p.telegram_id AND entry.wallet_id=p.wallet_id AND entry.mint=p.mint AND entry.side='buy'
 LEFT JOIN sniper.live_orders last_order ON last_order.id=op.last_exit_order_id AND last_order.telegram_id=p.telegram_id AND last_order.wallet_id=p.wallet_id AND last_order.mint=p.mint AND last_order.side='sell'
 LEFT JOIN LATERAL (SELECT sum(f.token_amount) token_amount FROM sniper.live_order_fills f WHERE f.order_id=entry.id AND f.position_id=p.id AND f.side='buy') entry_fill ON true
 WHERE p.quantity>0 AND op.quantity>0 AND op.enabled IS TRUE AND op.mode='live';
$function$;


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
       'peak_mark_price',p.peak_mark_price,'entry_token_amount',entry_fill.token_amount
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
