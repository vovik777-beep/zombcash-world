-- Align database release with runtime #509: no policy wall-clock delay.
-- Only the service role may invoke this control, and the runtime verifies
-- FINALIZED height > signed lastValidBlockHeight, two absent history lookups
-- and every account in the unchanged manifest before abandon_expired.
-- All other eligibility, signature and receipt guards remain unchanged.
BEGIN;
SET LOCAL lock_timeout='3s';
CREATE OR REPLACE FUNCTION public.sniper_wallet_rent_control(
 p_action text, p_telegram_id bigint, p_request_id uuid DEFAULT NULL::uuid,
 p_items jsonb DEFAULT NULL::jsonb, p_signature text DEFAULT NULL::text,
 p_fee bigint DEFAULT NULL::bigint, p_net bigint DEFAULT NULL::bigint,
 p_error text DEFAULT NULL::text, p_block_height bigint DEFAULT NULL::bigint
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
 w sniper.wallets%ROWTYPE;
 r sniper.wallet_rent_requests%ROWTYPE;
 item jsonb;
 valid boolean;
 eligible text[];
 gross bigint;
BEGIN
 SELECT * INTO w FROM sniper.wallets WHERE telegram_id=p_telegram_id
   AND public_key='2W8h4sKW7CXc3E3ErfQmjMJD2G8Jxzfe9ZmtXqqQgDuA'
   AND status='active' AND custody_mode='managed';
 IF NOT FOUND THEN RAISE EXCEPTION 'rent_managed_wallet_not_allowlisted'; END IF;

 IF p_action IN ('scan','status') THEN
   SELECT * INTO r FROM sniper.wallet_rent_requests WHERE wallet_id=w.id
      ORDER BY (status IN ('claimed','signed')) DESC, created_at DESC LIMIT 1;
   IF p_action='status' THEN
     RETURN pg_catalog.jsonb_build_object('ok',true,'wallet_id',w.id,'public_key',w.public_key,'request',CASE WHEN r.request_id IS NULL THEN NULL ELSE pg_catalog.to_jsonb(r) END);
   END IF;
   SELECT pg_catalog.array_agg(mint) INTO eligible FROM (
     SELECT DISTINCT p.mint FROM sniper.positions p WHERE p.wallet_id=w.id AND p.status='closed'
       AND NOT EXISTS(SELECT 1 FROM sniper.positions a WHERE a.wallet_id=w.id AND a.mint=p.mint AND a.status IN ('watching','buy_pending','open','sell_pending','parked'))
       AND NOT EXISTS(SELECT 1 FROM sniper.live_orders o WHERE o.wallet_id=w.id AND o.mint=p.mint AND (o.created_at>pg_catalog.now()-interval '90 seconds' OR o.status IN ('prepared','broadcasting','submitted','unknown') OR (o.status='confirmed' AND NOT EXISTS(SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id))))
       AND NOT EXISTS(SELECT 1 FROM sniper.rent_reclaim_batches_20261218 b WHERE b.wallet_id=w.id AND (b.status IN ('claimed','signed') OR (b.status='pending' AND b.expires_at>pg_catalog.now())) AND b.items @> pg_catalog.jsonb_build_array(pg_catalog.jsonb_build_object('mint',p.mint)))
     ORDER BY p.mint LIMIT 5000
   ) eligible_rows;
   RETURN pg_catalog.jsonb_build_object('ok',true,'wallet_id',w.id,'public_key',w.public_key,
     'eligible_mints',coalesce(eligible,'{}'::text[]),'request',CASE WHEN r.request_id IS NULL THEN NULL ELSE pg_catalog.to_jsonb(r) END,
     'withdrawal_active',EXISTS(SELECT 1 FROM sniper.wallet_withdrawals a WHERE a.wallet_id=w.id AND a.status IN ('prepared','broadcasting','submitted','unknown')));
 END IF;

 PERFORM pg_catalog.pg_advisory_xact_lock(20261218,237);
 IF p_action='claim' THEN
   UPDATE sniper.wallet_rent_requests SET status='skipped',error_code='unsigned_claim_expired',updated_at=pg_catalog.now()
     WHERE wallet_id=w.id AND status='claimed' AND signature IS NULL AND updated_at<pg_catalog.now()-interval '3 minutes';
   SELECT * INTO r FROM sniper.wallet_rent_requests WHERE wallet_id=w.id AND (request_id=p_request_id OR status IN ('claimed','signed'))
     ORDER BY (status IN ('claimed','signed')) DESC,created_at DESC LIMIT 1;
   IF FOUND THEN RETURN pg_catalog.to_jsonb(r)||pg_catalog.jsonb_build_object('new_claim',false); END IF;
   IF p_request_id IS NULL OR p_items IS NULL OR pg_catalog.jsonb_typeof(p_items)<>'array' OR pg_catalog.jsonb_array_length(p_items) NOT BETWEEN 1 AND 16 OR p_fee IS NULL OR p_fee NOT BETWEEN 1 AND 10000 THEN RAISE EXCEPTION 'rent_invalid_manifest'; END IF;
   IF (SELECT count(DISTINCT v->>'address') FROM pg_catalog.jsonb_array_elements(p_items) v)<>pg_catalog.jsonb_array_length(p_items)
      OR (SELECT count(DISTINCT v->>'mint') FROM pg_catalog.jsonb_array_elements(p_items) v)<>pg_catalog.jsonb_array_length(p_items) THEN RAISE EXCEPTION 'rent_duplicate_account'; END IF;
   r.items:=p_items;
 ELSIF p_action IN ('sign','skip','fail','confirm','abandon_expired') THEN
   SELECT * INTO r FROM sniper.wallet_rent_requests WHERE wallet_id=w.id AND request_id=p_request_id FOR UPDATE;
   IF NOT FOUND THEN RAISE EXCEPTION 'rent_request_not_found'; END IF;
 ELSE RAISE EXCEPTION 'rent_invalid_action'; END IF;

 IF p_action IN ('claim','sign') THEN
   IF p_action='sign' AND (r.status<>'claimed' OR r.signature IS NOT NULL OR r.updated_at<pg_catalog.now()-interval '3 minutes') THEN RETURN pg_catalog.jsonb_build_object('ok',false); END IF;
   IF EXISTS(SELECT 1 FROM sniper.wallet_withdrawals a WHERE a.wallet_id=w.id AND a.status IN ('prepared','broadcasting','submitted','unknown')) THEN RETURN pg_catalog.jsonb_build_object('ok',false,'error','withdrawal_active'); END IF;
   FOR item IN SELECT value FROM pg_catalog.jsonb_array_elements(r.items) LOOP
     valid := item->>'amount'='0' AND item->>'mint' ~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$' AND item->>'address' ~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'
       AND item->>'mint'<>'So11111111111111111111111111111111111111112'
       AND item->>'program' IN ('TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA','TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb')
       AND item->>'rent' ~ '^[0-9]{1,15}$' AND (item->>'rent')::bigint>0 AND item->>'decimals' ~ '^[0-9]{1,2}$' AND (item->>'decimals')::int BETWEEN 0 AND 18
       AND (
         EXISTS(SELECT 1 FROM sniper.positions p WHERE p.wallet_id=w.id AND p.mint=item->>'mint' AND p.status='closed')
         OR NOT EXISTS(SELECT 1 FROM sniper.positions p WHERE p.wallet_id=w.id AND p.mint=item->>'mint')
       )
       AND NOT EXISTS(SELECT 1 FROM sniper.positions p WHERE p.wallet_id=w.id AND p.mint=item->>'mint' AND p.status IN ('watching','buy_pending','open','sell_pending','parked'))
       AND NOT EXISTS(SELECT 1 FROM sniper.live_orders o WHERE o.wallet_id=w.id AND o.mint=item->>'mint' AND (o.created_at>pg_catalog.now()-interval '90 seconds' OR o.status IN ('prepared','broadcasting','submitted','unknown') OR (o.status='confirmed' AND NOT EXISTS(SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id))))
       AND NOT EXISTS(SELECT 1 FROM sniper.rent_reclaim_batches_20261218 b WHERE b.wallet_id=w.id AND (b.status IN ('claimed','signed') OR (b.status='pending' AND b.expires_at>pg_catalog.now())) AND b.items @> pg_catalog.jsonb_build_array(pg_catalog.jsonb_build_object('mint',item->>'mint')));
     IF valid IS NOT TRUE THEN RETURN pg_catalog.jsonb_build_object('ok',false,'error','protected_or_changed_account'); END IF;
   END LOOP;
   SELECT sum((v->>'rent')::bigint) INTO gross FROM pg_catalog.jsonb_array_elements(r.items) v;
   IF p_action='claim' THEN
     IF gross<=p_fee THEN RETURN pg_catalog.jsonb_build_object('ok',false,'error','rent_below_fee'); END IF;
     INSERT INTO sniper.wallet_rent_requests(request_id,wallet_id,telegram_id,items,status,fee_lamports) VALUES(p_request_id,w.id,p_telegram_id,p_items,'claimed',p_fee) RETURNING * INTO r;
     RETURN pg_catalog.to_jsonb(r)||pg_catalog.jsonb_build_object('new_claim',true,'ok',true);
   END IF;
   IF p_signature IS NULL OR p_signature !~ '^[1-9A-HJ-NP-Za-km-z]{80,100}$' OR p_block_height IS NULL OR p_block_height<=0 THEN RAISE EXCEPTION 'rent_signature_invalid'; END IF;
   UPDATE sniper.wallet_rent_requests SET status='signed',signature=p_signature,last_valid_block_height=p_block_height,updated_at=pg_catalog.now() WHERE request_id=r.request_id;
   RETURN pg_catalog.jsonb_build_object('ok',true);
 ELSIF p_action='skip' AND r.status='claimed' AND r.signature IS NULL THEN
   UPDATE sniper.wallet_rent_requests SET status='skipped',error_code=left(p_error,120),updated_at=pg_catalog.now() WHERE request_id=r.request_id;
 ELSIF p_action='abandon_expired' AND r.status='signed' AND r.signature=p_signature
   AND r.last_valid_block_height IS NOT NULL AND p_block_height>r.last_valid_block_height THEN
   UPDATE sniper.wallet_rent_requests SET status='skipped',error_code='expired_signature_absent_accounts_unchanged',updated_at=pg_catalog.now() WHERE request_id=r.request_id;
 ELSIF p_action='fail' AND r.status='signed' AND r.signature=p_signature THEN
   UPDATE sniper.wallet_rent_requests SET status='failed',error_code='confirmed_chain_failure',updated_at=pg_catalog.now() WHERE request_id=r.request_id;
 ELSIF p_action='confirm' AND r.status='signed' AND r.signature=p_signature THEN
   SELECT sum((v->>'rent')::bigint) INTO gross FROM pg_catalog.jsonb_array_elements(r.items) v;
   IF p_fee IS NULL OR p_fee<>r.fee_lamports OR p_net IS NULL OR p_net<=0 OR p_net+p_fee<>gross THEN RETURN pg_catalog.jsonb_build_object('ok',false); END IF;
   UPDATE sniper.wallet_rent_requests SET status='confirmed',net_lamports=p_net,updated_at=pg_catalog.now() WHERE request_id=r.request_id;
 ELSE RETURN pg_catalog.jsonb_build_object('ok',false); END IF;
 RETURN pg_catalog.jsonb_build_object('ok',true);
END $function$;


COMMIT;
