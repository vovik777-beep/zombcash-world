-- Correct historical zero-balance closures only when an actual full SOL sale is proven.
-- Never reopen or occupy a slot. Only scan the recent 24h backlog, one row per sweep.
CREATE OR REPLACE FUNCTION public.sniper_live_historical_external_sale_candidates()
RETURNS TABLE(position_id uuid, wallet_id uuid, mint text, public_key text, expected_quantity numeric,
 opened_at timestamptz, closed_at timestamptz, known_order_signatures jsonb, reconciled_signatures jsonb)
LANGUAGE sql SECURITY DEFINER SET search_path TO ''
AS $function$
 WITH candidate AS MATERIALIZED (
  SELECT p.id
    FROM sniper.positions p
   WHERE p.status='closed' AND p.close_reason='external_balance_zero_reconciled'
     AND p.closed_at>pg_catalog.now()-interval '24 hours'
     AND (p.external_balance_checked_at IS NULL OR p.external_balance_checked_at<pg_catalog.now()-interval '10 minutes')
     AND EXISTS(SELECT 1 FROM sniper.position_external_balance_reconciliations a WHERE a.position_id=p.id)
   ORDER BY p.external_balance_checked_at NULLS FIRST,p.closed_at DESC,p.id LIMIT 1
 )
 SELECT p.id,p.wallet_id,p.mint,w.public_key,
  coalesce((SELECT sum(CASE WHEN f.side='buy' THEN f.token_amount ELSE -f.token_amount END)
    FROM sniper.live_order_fills f WHERE f.position_id=p.id),0)
  - coalesce((SELECT sum(f.token_amount) FROM sniper.position_external_sell_fills f WHERE f.position_id=p.id),0)
  - coalesce((SELECT sum(f.token_amount) FROM sniper.position_unlinked_external_sell_fills f WHERE f.position_id=p.id),0),
  p.opened_at,p.closed_at,
  coalesce((SELECT pg_catalog.jsonb_agg(DISTINCT o.signature) FROM sniper.live_orders o
     WHERE o.wallet_id=p.wallet_id AND o.mint=p.mint AND o.signature IS NOT NULL),'[]'::jsonb),
  coalesce((SELECT pg_catalog.jsonb_agg(DISTINCT x.signature) FROM (
     SELECT f.signature FROM sniper.position_external_sell_fills f WHERE f.wallet_id=p.wallet_id AND f.mint=p.mint
     UNION SELECT f.signature FROM sniper.position_unlinked_external_sell_fills f WHERE f.wallet_id=p.wallet_id AND f.mint=p.mint
  ) x),'[]'::jsonb)
 FROM candidate c JOIN sniper.positions p ON p.id=c.id
 JOIN sniper.wallets w ON w.id=p.wallet_id AND w.telegram_id=p.telegram_id AND w.chain='solana';
$function$;

CREATE OR REPLACE FUNCTION public.sniper_live_historical_external_sale_touch(p_position_id uuid)
RETURNS void LANGUAGE sql SECURITY DEFINER SET search_path TO ''
AS $function$
 UPDATE sniper.positions SET external_balance_checked_at=pg_catalog.now()
 WHERE id=p_position_id AND status='closed' AND close_reason='external_balance_zero_reconciled';
$function$;

CREATE OR REPLACE FUNCTION public.sniper_live_position_apply_historical_external_sale(
 p_position_id uuid,p_expected_quantity numeric,p_fills jsonb
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $function$
DECLARE
 p sniper.positions%rowtype;
 v_quantity numeric;
 v_signature text;
 v_tokens numeric;
 v_sol numeric;
 v_fee numeric;
 v_slot bigint;
 v_time timestamptz;
 v_event timestamptz;
 v_initial numeric;
 v_proceeds numeric;
 v_fees numeric;
 v_net numeric;
BEGIN
 IF p_position_id IS NULL OR p_expected_quantity IS NULL OR p_expected_quantity<=0
    OR pg_catalog.jsonb_typeof(p_fills) IS DISTINCT FROM 'array'
    OR pg_catalog.jsonb_array_length(p_fills)<>1 THEN
   RETURN pg_catalog.jsonb_build_object('applied',false,'reason','invalid_full_sale_evidence');
 END IF;
 SELECT * INTO p FROM sniper.positions WHERE id=p_position_id;
 IF NOT FOUND THEN RETURN pg_catalog.jsonb_build_object('applied',false,'reason','position_not_found'); END IF;
 PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(p.telegram_id::text||':'||p.wallet_id::text||':'||p.mint,0));
 SELECT * INTO p FROM sniper.positions WHERE id=p_position_id FOR UPDATE;
 IF NOT FOUND OR p.status<>'closed' OR p.close_reason<>'external_balance_zero_reconciled'
   OR p.quantity<>0 OR p.closed_at IS NULL OR p.initial_invested_sol IS NULL
   OR NOT EXISTS(SELECT 1 FROM sniper.position_external_balance_reconciliations a WHERE a.position_id=p.id)
 THEN RETURN pg_catalog.jsonb_build_object('applied',false,'reason','historical_position_changed'); END IF;
 -- Derive outstanding tokens from retained confirmed fill records, never infer sale from zero balance.
 SELECT coalesce((SELECT sum(CASE WHEN f.side='buy' THEN f.token_amount ELSE -f.token_amount END)
    FROM sniper.live_order_fills f WHERE f.position_id=p.id),0)
  - coalesce((SELECT sum(f.token_amount) FROM sniper.position_external_sell_fills f WHERE f.position_id=p.id),0)
  - coalesce((SELECT sum(f.token_amount) FROM sniper.position_unlinked_external_sell_fills f WHERE f.position_id=p.id),0)
 INTO v_quantity;
 v_signature:=p_fills->0->>'signature';
 v_tokens:=(p_fills->0->>'token_amount')::numeric;
 v_sol:=(p_fills->0->>'sol_amount')::numeric;
 v_fee:=(p_fills->0->>'fee_sol')::numeric;
 v_slot:=(p_fills->0->>'chain_slot')::bigint;
 v_time:=(p_fills->0->>'block_time')::timestamptz;
 v_event:=(p_fills->0->>'event_at')::timestamptz;
 IF v_quantity IS DISTINCT FROM p_expected_quantity OR v_tokens IS DISTINCT FROM v_quantity
   OR v_signature IS NULL OR v_signature !~ '^[1-9A-HJ-NP-Za-km-z]{80,100}$'
   OR v_sol IS NULL OR v_sol<=0 OR v_sol::text IN ('NaN','Infinity','-Infinity')
   OR v_fee IS NULL OR v_fee<0 OR v_fee::text IN ('NaN','Infinity','-Infinity')
   OR v_slot IS NULL OR v_slot<=0 OR v_time IS NULL OR v_event IS DISTINCT FROM v_time
   OR v_time<p.opened_at OR v_time>p.closed_at
 THEN RETURN pg_catalog.jsonb_build_object('applied',false,'reason','historical_evidence_mismatch'); END IF;
 IF EXISTS(SELECT 1 FROM sniper.live_orders o WHERE o.signature=v_signature)
   OR EXISTS(SELECT 1 FROM sniper.position_external_sell_fills f WHERE f.wallet_id=p.wallet_id AND f.mint=p.mint AND f.signature=v_signature)
   OR EXISTS(SELECT 1 FROM sniper.position_unlinked_external_sell_fills f WHERE f.wallet_id=p.wallet_id AND f.mint=p.mint AND f.signature=v_signature)
   OR EXISTS(SELECT 1 FROM sniper.positions other WHERE other.id<>p.id AND other.wallet_id=p.wallet_id AND other.mint=p.mint
     AND other.opened_at<=v_time AND (other.closed_at IS NULL OR other.closed_at>=v_time) AND other.status IN ('open','parked','closed','buy_pending','sell_pending'))
   OR EXISTS(SELECT 1 FROM sniper.live_orders o WHERE o.wallet_id=p.wallet_id AND o.mint=p.mint
     AND (o.status IN ('prepared','broadcasting','submitted','unknown')
       OR (o.status='confirmed' AND NOT EXISTS(SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id))))
 THEN RETURN pg_catalog.jsonb_build_object('applied',false,'reason','duplicate_ambiguous_or_pending'); END IF;
 v_initial:=p.initial_invested_sol;
 v_proceeds:=coalesce(p.realized_proceeds_sol,0)+v_sol;
 v_fees:=coalesce(p.total_fees_sol,0)+v_fee;
 v_net:=v_proceeds-v_initial-v_fees;
 INSERT INTO sniper.position_unlinked_external_sell_fills(position_id,telegram_id,wallet_id,mint,signature,token_amount,sol_amount,fee_sol,price_sol,chain_slot,block_time,event_at)
 VALUES(p.id,p.telegram_id,p.wallet_id,p.mint,v_signature,v_tokens,v_sol,v_fee,v_sol/v_tokens,v_slot,v_time,v_event);
 UPDATE sniper.positions SET realized_proceeds_sol=v_proceeds,total_fees_sol=v_fees,
   gross_pnl_sol=v_proceeds-v_initial,net_pnl_sol=v_net,
   net_pnl_pct=CASE WHEN v_initial>0 THEN v_net/v_initial*100 ELSE 0 END,
   close_reason='external_sell_fill_reconciled',updated_at=pg_catalog.now()
 WHERE id=p.id;
 RETURN pg_catalog.jsonb_build_object('applied',true,'positionId',p.id,'solAmount',v_sol,'status','closed');
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_historical_external_sale_candidates() FROM PUBLIC,anon,authenticated;
REVOKE ALL ON FUNCTION public.sniper_live_historical_external_sale_touch(uuid) FROM PUBLIC,anon,authenticated;
REVOKE ALL ON FUNCTION public.sniper_live_position_apply_historical_external_sale(uuid,numeric,jsonb) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_historical_external_sale_candidates() TO service_role;
GRANT EXECUTE ON FUNCTION public.sniper_live_historical_external_sale_touch(uuid) TO service_role;
GRANT EXECUTE ON FUNCTION public.sniper_live_position_apply_historical_external_sale(uuid,numeric,jsonb) TO service_role;
