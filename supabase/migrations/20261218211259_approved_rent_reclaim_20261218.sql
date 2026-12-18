-- One-off user-approved rent reclamation, exact wallet and immutable approved manifests.
CREATE TABLE IF NOT EXISTS sniper.rent_reclaim_batches_20261218 (
 batch_no integer PRIMARY KEY CHECK(batch_no BETWEEN 1 AND 100),
 wallet_id uuid NOT NULL REFERENCES sniper.wallets(id),
 telegram_id bigint NOT NULL,
 kind text NOT NULL CHECK(kind IN ('close','burn')),
 items jsonb NOT NULL CHECK(jsonb_typeof(items)='array' AND jsonb_array_length(items) BETWEEN 1 AND 16),
 status text NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','claimed','signed','confirmed','skipped','failed')),
 signature text UNIQUE,
 fee_lamports bigint,
 net_lamports bigint,
 error_code text,
 approved_at timestamptz NOT NULL DEFAULT now(),
 expires_at timestamptz NOT NULL,
 updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS rent_reclaim_single_active_20261218 ON sniper.rent_reclaim_batches_20261218 ((1)) WHERE status IN ('claimed','signed');
ALTER TABLE sniper.rent_reclaim_batches_20261218 ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON sniper.rent_reclaim_batches_20261218 FROM PUBLIC,anon,authenticated;

CREATE OR REPLACE FUNCTION public.sniper_reclaim_20261218(
 p_action text,p_batch integer DEFAULT NULL,p_signature text DEFAULT NULL,
 p_fee bigint DEFAULT NULL,p_net bigint DEFAULT NULL,p_error text DEFAULT NULL)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path='' AS $$
DECLARE b sniper.rent_reclaim_batches_20261218%ROWTYPE; item jsonb; valid boolean; upd integer; total_rent bigint;
BEGIN
 PERFORM pg_catalog.pg_advisory_xact_lock(20261218, 237);
 -- The one-time job is inaccessible to public clients; even service calls are
 -- bound to the exact explicitly approved source wallet.
 IF p_action='next' THEN
   SELECT * INTO b FROM sniper.rent_reclaim_batches_20261218
    WHERE status IN ('claimed','signed') ORDER BY batch_no LIMIT 1 FOR UPDATE;
   IF FOUND THEN RETURN to_jsonb(b); END IF;
   IF EXISTS (SELECT 1 FROM sniper.rent_reclaim_batches_20261218 WHERE status='failed') THEN RETURN NULL; END IF;
   SELECT * INTO b FROM sniper.rent_reclaim_batches_20261218
    WHERE status='pending' AND expires_at>now() ORDER BY batch_no LIMIT 1 FOR UPDATE;
   IF NOT FOUND THEN RETURN NULL; END IF;
   UPDATE sniper.rent_reclaim_batches_20261218 SET status='claimed',updated_at=now()
     WHERE batch_no=b.batch_no RETURNING * INTO b;
   RETURN to_jsonb(b)||jsonb_build_object('new_claim',true);
 END IF;
 SELECT * INTO b FROM sniper.rent_reclaim_batches_20261218 WHERE batch_no=p_batch FOR UPDATE;
 IF NOT FOUND THEN RAISE EXCEPTION 'rent_batch_not_found'; END IF;
 IF NOT EXISTS(SELECT 1 FROM sniper.wallets w WHERE w.id=b.wallet_id AND w.telegram_id=b.telegram_id
  AND w.public_key='2W8h4sKW7CXc3E3ErfQmjMJD2G8Jxzfe9ZmtXqqQgDuA' AND w.status='active' AND w.custody_mode='managed') THEN
  RAISE EXCEPTION 'rent_wallet_mismatch';
 END IF;
 IF p_action IN ('validate','sign') THEN
  IF b.status<>'claimed' OR b.expires_at<=now() THEN RETURN jsonb_build_object('ok',false); END IF;
  IF EXISTS(SELECT 1 FROM sniper.wallet_withdrawals w WHERE w.wallet_id=b.wallet_id AND w.status IN ('prepared','broadcasting','submitted','unknown')) THEN
    RETURN jsonb_build_object('ok',false);
  END IF;
  FOR item IN SELECT value FROM jsonb_array_elements(b.items) LOOP
   IF EXISTS(SELECT 1 FROM sniper.live_orders o WHERE o.wallet_id=b.wallet_id AND o.mint=item->>'mint'
       AND (o.status IN ('prepared','broadcasting','submitted','unknown') OR
       (o.status='confirmed' AND NOT EXISTS(SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id)))) THEN
     RETURN jsonb_build_object('ok',false);
   END IF;
   IF b.kind='close' THEN
    valid := item->>'amount'='0'
      AND EXISTS(SELECT 1 FROM sniper.positions p WHERE p.wallet_id=b.wallet_id AND p.mint=item->>'mint' AND p.status='closed')
      AND NOT EXISTS(SELECT 1 FROM sniper.positions p WHERE p.wallet_id=b.wallet_id AND p.mint=item->>'mint'
       AND p.status IN ('watching','buy_pending','open','sell_pending','parked'))
      AND NOT EXISTS(SELECT 1 FROM sniper.live_orders o WHERE o.wallet_id=b.wallet_id AND o.mint=item->>'mint' AND o.created_at>now()-interval '90 seconds');
   ELSE
    valid := jsonb_array_length(b.items)=1
      AND EXISTS(SELECT 1 FROM sniper.positions p WHERE p.id=(item->>'position_id')::uuid AND p.wallet_id=b.wallet_id
      AND p.mint=item->>'mint' AND p.status='parked' AND p.quantity=(item->>'quantity')::numeric AND p.quantity>0)
      AND NOT EXISTS(SELECT 1 FROM sniper.positions p WHERE p.wallet_id=b.wallet_id AND p.mint=item->>'mint'
       AND p.id<>(item->>'position_id')::uuid AND p.status IN ('watching','buy_pending','open','sell_pending','parked'));
   END IF;
   IF valid IS NOT TRUE THEN RETURN jsonb_build_object('ok',false); END IF;
  END LOOP;
  IF p_action='sign' THEN
   IF p_signature IS NULL OR p_signature !~ '^[1-9A-HJ-NP-Za-km-z]{80,100}$' THEN RAISE EXCEPTION 'rent_signature_invalid'; END IF;
   UPDATE sniper.rent_reclaim_batches_20261218 SET status='signed',signature=p_signature,updated_at=now() WHERE batch_no=p_batch;
  END IF;
  RETURN jsonb_build_object('ok',true);
 ELSIF p_action='skip' AND b.status='claimed' THEN
  UPDATE sniper.rent_reclaim_batches_20261218 SET status='skipped',error_code=left(p_error,120),updated_at=now() WHERE batch_no=p_batch;
  RETURN jsonb_build_object('ok',true);
 ELSIF p_action='fail' AND b.status='signed' AND p_signature=b.signature THEN
  UPDATE sniper.rent_reclaim_batches_20261218 SET status='failed',error_code=left(p_error,120),updated_at=now() WHERE batch_no=p_batch;
  RETURN jsonb_build_object('ok',true);
 ELSIF p_action='confirm' AND b.status='signed' AND p_signature=b.signature THEN
  SELECT sum((v->>'rent')::bigint) INTO total_rent FROM jsonb_array_elements(b.items) AS v;
  IF p_fee IS NULL OR p_net IS NULL OR p_fee<0 OR p_fee>10000 OR p_net<=0 OR p_net+p_fee<>total_rent THEN RAISE EXCEPTION 'rent_delta_mismatch'; END IF;
  IF b.kind='burn' THEN
   item:=b.items->0;
   UPDATE sniper.positions p SET
      status='closed',quantity=0,invested_sol=0,expected_exit_sol=0,
      gross_pnl_sol=coalesce(p.realized_proceeds_sol,0)-coalesce(p.initial_invested_sol,p.invested_sol,0),
      total_fees_sol=coalesce(p.total_fees_sol,0)+p_fee::numeric/1000000000,
      net_pnl_sol=coalesce(p.realized_proceeds_sol,0)-coalesce(p.initial_invested_sol,p.invested_sol,0)-coalesce(p.total_fees_sol,0)-p_fee::numeric/1000000000,
      net_pnl_pct=CASE WHEN coalesce(p.initial_invested_sol,p.invested_sol,0)>0 THEN 100*(coalesce(p.realized_proceeds_sol,0)-coalesce(p.initial_invested_sol,p.invested_sol,0)-coalesce(p.total_fees_sol,0)-p_fee::numeric/1000000000)/coalesce(p.initial_invested_sol,p.invested_sol) ELSE 0 END,
      parked_reason='burned_for_rent_reclaim; no sell; tx='||p_signature,closed_at=now(),updated_at=now()
   WHERE p.id=(item->>'position_id')::uuid AND p.wallet_id=b.wallet_id AND p.status='parked' AND p.quantity=(item->>'quantity')::numeric;
   GET DIAGNOSTICS upd=ROW_COUNT;
   IF upd<>1 THEN RAISE EXCEPTION 'rent_burn_ledger_changed'; END IF;
  END IF;
  UPDATE sniper.rent_reclaim_batches_20261218 SET status='confirmed',fee_lamports=p_fee,net_lamports=p_net,updated_at=now() WHERE batch_no=p_batch;
  RETURN jsonb_build_object('ok',true);
 END IF;
 RETURN jsonb_build_object('ok',false);
END $$;
REVOKE ALL ON FUNCTION public.sniper_reclaim_20261218(text,integer,text,bigint,bigint,text) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_reclaim_20261218(text,integer,text,bigint,bigint,text) TO service_role;
