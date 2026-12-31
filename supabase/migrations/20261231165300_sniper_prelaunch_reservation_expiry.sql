-- Extend the existing service-role-only route setter and reconciling RPC.
-- No signed order can be expired by the new path; no permissions change.
CREATE OR REPLACE FUNCTION public.sniper_live_order_set_execution_route(p_order_id uuid, p_execution_route text)
 RETURNS boolean
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE
  v_route text := pg_catalog.lower(pg_catalog.btrim(coalesce(p_execution_route, '')));
BEGIN
  IF p_order_id IS NULL OR v_route NOT IN (
    'jupiter', 'pumpportal_fallback', 'first_launch_pumpportal', 'pumpportal', 'shrine'
  ) THEN
    RETURN false;
  END IF;

  UPDATE sniper.live_orders
     SET source_attribution = pg_catalog.jsonb_set(
           coalesce(source_attribution, '{}'::jsonb),
           '{execution_route}',
           pg_catalog.to_jsonb(v_route),
           true
         ),
         updated_at = pg_catalog.now()
   WHERE id = p_order_id
     AND side = 'buy'
     AND status = 'broadcasting'
     AND source_attribution <> '{}'::jsonb
     AND source_attribution ? 'candidate_feed'
     AND (
       v_route <> 'shrine'
       OR (
         source_attribution->>'strategy' = 'pre_launch_entry'
         AND upper(coalesce(source_attribution->>'launch_protocol',''))
             IN ('BONK','STONKFUN','METEORA_DBC')
         OR (
           source_attribution->>'strategy' = 'pre_launch_entry'
           AND source_attribution->>'execution_route' = 'pump'
           AND source_attribution->'buy_reservation_required_v1' = 'true'::jsonb
           AND source_attribution->>'quote_mint' IN (
             '11111111111111111111111111111111',
             'So11111111111111111111111111111111111111112'
           )
         )
       )
     );

  RETURN FOUND;
END;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_live_unknown_orders()
 RETURNS TABLE(order_id uuid, telegram_id bigint, mint text, side text, signature text, chain_slot bigint, created_at timestamp with time zone, status text)
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
BEGIN
 -- A prepared order has not claimed the broadcasting transition. If a worker
 -- later resumes, the atomic transition rejects failed -> broadcasting.
 -- Never expire a signed, broadcasting, submitted or filled order here.
 WITH stale AS (
   SELECT s.id FROM sniper.live_orders s
   WHERE s.status='prepared'
     AND s.created_at<pg_catalog.now()-interval '120 seconds'
     AND s.updated_at<pg_catalog.now()-interval '120 seconds'
     AND s.signature IS NULL AND s.broadcast_started_at IS NULL
     AND s.submitted_at IS NULL AND s.confirmed_at IS NULL
     AND NOT EXISTS (SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=s.id)
   ORDER BY s.created_at ASC
   LIMIT 10 FOR UPDATE SKIP LOCKED
 )
 UPDATE sniper.live_orders s
   SET status='failed',error_code='stale_prepared_never_broadcast',updated_at=pg_catalog.now()
 FROM stale v
 WHERE s.id=v.id AND s.status='prepared'
   AND s.signature IS NULL AND s.broadcast_started_at IS NULL;

 -- Only new orders explicitly marked by the production lifecycle can use
 -- this fast path. The durable submitted transition is the relay fence:
 -- a worker resuming after this update cannot reserve a signature or send.
 WITH abandoned AS (
   SELECT s.id FROM sniper.live_orders s
   WHERE s.side='buy' AND s.status IN ('broadcasting','unknown')
     AND s.source_attribution->>'strategy'='pre_launch_entry'
     AND s.source_attribution->'buy_reservation_required_v1'='true'::jsonb
     AND s.signature IS NULL AND s.submitted_at IS NULL AND s.confirmed_at IS NULL
     AND s.broadcast_started_at < pg_catalog.now()-interval '90 seconds'
     AND s.updated_at < pg_catalog.now()-interval '90 seconds'
     AND NOT EXISTS (SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=s.id)
   ORDER BY s.updated_at ASC LIMIT 10 FOR UPDATE SKIP LOCKED
 )
 UPDATE sniper.live_orders s
 SET status='failed',error_code='stale_prelaunch_buy_never_reserved_signature',updated_at=pg_catalog.now()
 FROM abandoned a WHERE s.id=a.id AND s.status IN ('broadcasting','unknown')
   AND s.signature IS NULL AND s.submitted_at IS NULL AND s.confirmed_at IS NULL;

 RETURN QUERY
 SELECT o.id,o.telegram_id,o.mint,o.side,o.signature,o.chain_slot,o.created_at,o.status
 FROM sniper.live_orders o
 WHERE (
   (o.status='unknown' AND (o.signature IS NULL OR o.signature<>''))
   -- A process restart after submitted but before terminal confirmation must
   -- not strand a signed order. Reuse the existing signature reconciler only.
   OR (o.status='submitted' AND o.signature IS NOT NULL AND o.signature<>''
       AND o.updated_at<=pg_catalog.now()-interval '45 seconds')
   OR (o.status='broadcasting' AND o.side IN ('buy','sell') AND o.signature IS NULL
       AND o.created_at<=pg_catalog.now()-interval '180 seconds')
 )
 AND (o.unknown_reconciled_at IS NULL OR o.unknown_reconciled_at<pg_catalog.now()-interval '15 seconds')
 ORDER BY coalesce(o.unknown_reconciled_at,o.updated_at) ASC
 LIMIT 10;
END;
$function$;
