-- Applied on production as 20261219182129.
-- Release only provably unclaimed prepared orders in the existing reconciler.
-- No balance, position, fill, or signed order is altered; claim and retry guards remain.
SET LOCAL lock_timeout='3s';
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

CREATE OR REPLACE FUNCTION public.sniper_live_exit_retry_allowed(p_order_id uuid, p_cooldown_seconds integer DEFAULT 30)
 RETURNS boolean
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE
  v_status text;
  v_side text;
  v_created_at timestamptz;
  v_error_code text;
  v_updated_at timestamptz;
  v_signature text;
  v_cooldown_seconds integer := greatest(1, least(coalesce(p_cooldown_seconds, 30), 900));
BEGIN
  IF p_order_id IS NULL THEN RETURN true; END IF;

  SELECT o.status, o.side, o.created_at, o.error_code, o.updated_at, o.signature
    INTO v_status, v_side, v_created_at, v_error_code, v_updated_at, v_signature
    FROM sniper.live_orders o
   WHERE o.id = p_order_id;

  IF NOT FOUND OR v_side <> 'sell' THEN RETURN false; END IF;

  IF v_status = 'confirmed' THEN
    RETURN EXISTS (
      SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id = p_order_id
    );
  END IF;

  -- The reconciler has already waited 180s and observed no signature or
  -- getTransaction result. Do not make this terminal SELL wait the remainder
  -- of a generic 300s rejection cooldown. Re-preflight and balance checks
  -- remain mandatory in the caller; all other failure paths retain cooldown.
  IF v_status = 'failed'
     AND v_error_code = 'signature_absent_after_blockhash_expiry'
     AND v_signature IS NOT NULL THEN
    RETURN v_created_at <= pg_catalog.now() - interval '180 seconds'
       AND v_updated_at <= pg_catalog.now() - interval '5 seconds';
  END IF;

  -- Only a signed SELL proven failed at confirmed/finalized commitment may
  -- recover early. Limit fast recovery to one per mint/wallet per rolling
  -- minute; repeated failures retain the existing generic cooldown.
  IF v_status = 'failed'
     AND v_error_code = 'confirmed_sell_chain_failure'
     AND v_signature IS NOT NULL
     AND v_updated_at <= pg_catalog.now() - interval '5 seconds'
     AND (SELECT count(*)
          FROM sniper.live_orders recent
          JOIN sniper.live_orders target ON target.id=p_order_id
          WHERE recent.telegram_id=target.telegram_id
            AND recent.wallet_id=target.wallet_id
            AND recent.mint=target.mint
            AND recent.side='sell'
            AND recent.status='failed'
            AND recent.error_code='confirmed_sell_chain_failure'
            AND recent.updated_at>=pg_catalog.now()-interval '60 seconds'
         ) <= 1 THEN
    RETURN true;
  END IF;

  -- Both codes are thrown by unsigned simulation before signing or sending.
  -- No chain outcome is possible when this exact preflight error has no signature.
  -- Allow bounded re-quote/balance-checked retries; never shorten unknown/signed gates.
  IF v_status = 'failed'
     AND v_signature IS NULL
     AND v_error_code IN ('shrine_sell_preflight_failed','jupiter_sell_preflight_failed')
     AND v_updated_at <= pg_catalog.now() - interval '15 seconds'
     AND (SELECT count(*)
          FROM sniper.live_orders recent
          JOIN sniper.live_orders target ON target.id=p_order_id
          WHERE recent.telegram_id=target.telegram_id
            AND recent.wallet_id=target.wallet_id
            AND recent.mint=target.mint
            AND recent.side='sell'
            AND recent.status='failed'
            AND recent.signature IS NULL
            AND recent.error_code IN ('shrine_sell_preflight_failed','jupiter_sell_preflight_failed')
            AND recent.updated_at>=pg_catalog.now()-interval '60 seconds') <= 2 THEN
    RETURN true;
  END IF;

  IF v_status = 'failed'
     AND v_signature IS NULL
     AND v_error_code = 'stale_prepared_never_broadcast'
     AND v_created_at <= pg_catalog.now()-interval '120 seconds' THEN
    RETURN true;
  END IF;

  IF v_status = 'failed'
     AND v_error_code = 'pump_program_overflow_6024_after_fresh_quote' THEN
    -- Automatic retries are allowed only after the caller's full cooldown;
    -- PR #176 adds fresh multi-pool simulation before any new broadcast.
    RETURN v_created_at <= pg_catalog.now()
      - pg_catalog.make_interval(secs => v_cooldown_seconds);
  END IF;

  IF v_status = 'failed' THEN
    RETURN v_created_at <= pg_catalog.now()
      - pg_catalog.make_interval(secs => v_cooldown_seconds);
  END IF;

  IF v_status = 'unknown'
     AND v_created_at < pg_catalog.now() - interval '180 seconds' THEN
    RETURN true;
  END IF;

  RETURN false;
END;
$function$;
