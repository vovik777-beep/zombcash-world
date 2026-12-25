-- Reconcile signed SELLs whose executor stored FAILED although Solana confirmed them.
-- The application must prove chain confirmation before using the guarded transition marker.
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '15s';

CREATE OR REPLACE FUNCTION public.sniper_live_failed_signed_sell_orders()
RETURNS TABLE(
  order_id uuid,
  telegram_id bigint,
  mint text,
  signature text,
  chain_slot bigint
)
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $function$
  SELECT o.id, o.telegram_id, o.mint, o.signature, o.chain_slot
  FROM sniper.live_orders o
  WHERE o.side = 'sell'
    AND o.status = 'failed'
    AND o.signature IS NOT NULL
    AND o.signature <> ''
    AND (o.fill_reconciliation_attempted_at IS NULL
      OR o.fill_reconciliation_attempted_at <= pg_catalog.now() - interval '30 seconds')
    AND NOT EXISTS (
      SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id = o.id
    )
  ORDER BY o.updated_at ASC
  LIMIT 10;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_live_failed_sell_reconciliation_touch(p_order_id uuid)
RETURNS void
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $function$
  UPDATE sniper.live_orders o
  SET fill_reconciliation_attempted_at = pg_catalog.now()
  WHERE o.id = p_order_id
    AND o.side = 'sell'
    AND o.status = 'failed'
    AND o.signature IS NOT NULL;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_live_order_transition(
  p_order_id uuid,
  p_status text,
  p_signature text DEFAULT NULL::text,
  p_error_code text DEFAULT NULL::text,
  p_chain_slot bigint DEFAULT NULL::bigint
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_order sniper.live_orders%rowtype;
BEGIN
  IF p_order_id IS NULL OR p_status IS NULL
     OR p_status NOT IN ('broadcasting','submitted','confirmed','failed','unknown') THEN
    RAISE EXCEPTION 'invalid_live_order_transition';
  END IF;

  SELECT * INTO v_order
  FROM sniper.live_orders
  WHERE id = p_order_id
  FOR UPDATE;
  IF NOT FOUND THEN RAISE EXCEPTION 'live_order_not_found'; END IF;

  IF NOT (
    (v_order.status = p_status AND p_status IN ('confirmed','failed','unknown'))
    OR (v_order.status = 'prepared' AND p_status IN ('broadcasting','failed','unknown'))
    OR (v_order.status = 'broadcasting' AND p_status IN ('submitted','failed','unknown'))
    OR (v_order.status = 'submitted' AND p_status IN ('confirmed','failed','unknown'))
    OR (v_order.status = 'unknown' AND p_status IN ('confirmed','failed'))
    OR (v_order.status = 'unknown' AND p_status = 'unknown'
      AND v_order.signature IS NULL AND p_signature IS NOT NULL)
    OR (
      v_order.status = 'failed'
      AND p_status = 'confirmed'
      AND v_order.side = 'sell'
      AND v_order.signature IS NOT NULL
      AND p_signature = v_order.signature
      AND p_error_code = 'chain_reconciled_confirmed'
    )
  ) THEN
    RAISE EXCEPTION 'live_order_transition_not_allowed';
  END IF;

  IF p_status IN ('submitted','confirmed')
     AND coalesce(p_signature, v_order.signature) IS NULL THEN
    RAISE EXCEPTION 'live_order_signature_required';
  END IF;
  IF v_order.signature IS NOT NULL AND p_signature IS NOT NULL
     AND v_order.signature <> p_signature THEN
    RAISE EXCEPTION 'live_order_signature_immutable';
  END IF;

  UPDATE sniper.live_orders
  SET status = p_status,
      signature = coalesce(signature, p_signature),
      chain_slot = coalesce(p_chain_slot, chain_slot),
      error_code = CASE WHEN p_status IN ('failed','unknown')
        THEN nullif(pg_catalog.left(p_error_code,100),'') ELSE NULL END,
      broadcast_started_at = CASE WHEN p_status = 'broadcasting'
        THEN coalesce(broadcast_started_at, pg_catalog.now()) ELSE broadcast_started_at END,
      submitted_at = CASE WHEN p_status = 'submitted'
        THEN coalesce(submitted_at, pg_catalog.now()) ELSE submitted_at END,
      confirmed_at = CASE WHEN p_status = 'confirmed'
        THEN pg_catalog.now() ELSE confirmed_at END,
      updated_at = pg_catalog.now()
  WHERE id = p_order_id
  RETURNING * INTO v_order;

  RETURN pg_catalog.jsonb_build_object(
    'orderId', v_order.id,
    'status', v_order.status,
    'signature', v_order.signature,
    'chainSlot', v_order.chain_slot,
    'errorCode', v_order.error_code,
    'broadcastStartedAt', v_order.broadcast_started_at,
    'submittedAt', v_order.submitted_at,
    'confirmedAt', v_order.confirmed_at
  );
END;
$function$;
