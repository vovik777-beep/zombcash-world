-- Release Live slots held by stale SELL intents without declaring them sold.
-- The fill ledger remains able to apply a later confirmed fill to parked positions.
CREATE OR REPLACE FUNCTION public.sniper_live_auto_park_stale_pending_sells(
  p_min_age_seconds integer DEFAULT 300
)
RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_count integer := 0;
  v_min_age integer := greatest(120,least(coalesce(p_min_age_seconds,300),3600));
BEGIN
  WITH latest_sell AS (
    SELECT DISTINCT ON (o.telegram_id,o.wallet_id,o.mint)
           o.telegram_id,o.wallet_id,o.mint,o.id,o.status,o.signature,o.created_at
      FROM sniper.live_orders o
     WHERE o.side='sell'
     ORDER BY o.telegram_id,o.wallet_id,o.mint,o.created_at DESC,o.id DESC
  ),
  candidates AS (
    SELECT p.id,ls.id AS order_id,ls.status AS order_status
      FROM sniper.positions p
      JOIN latest_sell ls
        ON ls.telegram_id=p.telegram_id
       AND ls.wallet_id=p.wallet_id
       AND ls.mint=p.mint
     WHERE p.status='open'
       AND ls.created_at <= pg_catalog.now() - pg_catalog.make_interval(secs => v_min_age)
       AND (
         ls.status IN ('prepared','broadcasting','submitted','unknown')
         OR (ls.status='confirmed' AND ls.signature IS NOT NULL
             AND NOT EXISTS (
               SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=ls.id
             ))
       )
     FOR UPDATE OF p SKIP LOCKED
  )
  UPDATE sniper.positions p
     SET status='parked',
         parked_at=coalesce(p.parked_at,pg_catalog.now()),
         parked_reason='auto_parked_stale_sell_intent; slot released; unresolved transaction remains under chain reconciliation; token balance and cost basis preserved',
         last_exit_order_id=c.order_id,
         updated_at=pg_catalog.now()
    FROM candidates c
   WHERE p.id=c.id AND p.status='open';
  GET DIAGNOSTICS v_count=ROW_COUNT;
  RETURN v_count;
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_auto_park_stale_pending_sells(integer) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_auto_park_stale_pending_sells(integer) TO service_role;
