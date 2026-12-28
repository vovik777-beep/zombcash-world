-- First Launch: preserve all existing gates while using a four-second
-- independent-buy concentration sample and a stricter 40% largest-buy share.
DO $migration$
DECLARE
  v_definition text;
  v_three_second_anchor text := 'interval ''3 seconds''';
  v_four_second_replacement text := 'interval ''4 seconds''';
  v_window_anchor_count integer;
  v_share_anchor_count integer;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'sniper.first_launch_buy_candidates()'::pg_catalog.regprocedure
  ) INTO v_definition;

  v_window_anchor_count :=
    (pg_catalog.length(v_definition) -
     pg_catalog.length(pg_catalog.replace(v_definition, v_three_second_anchor, '')))
    / pg_catalog.length(v_three_second_anchor);
  v_share_anchor_count :=
    (pg_catalog.length(v_definition) -
     pg_catalog.length(pg_catalog.replace(v_definition, 'max_buy_share <= 0.50', '')))
    / pg_catalog.length('max_buy_share <= 0.50');

  IF v_window_anchor_count <> 4
     OR v_share_anchor_count <> 1
     OR pg_catalog.strpos(v_definition, 'live_entry_flow_quality_v2') = 0 THEN
    RAISE EXCEPTION 'First Launch definition drift: expected four 3s anchors, one 50%% share gate, and current flow-quality checks';
  END IF;

  v_definition := pg_catalog.replace(v_definition, v_three_second_anchor, v_four_second_replacement);
  v_definition := pg_catalog.replace(v_definition, 'max_buy_share <= 0.50', 'max_buy_share <= 0.40');
  EXECUTE v_definition;
END
$migration$;

-- New Boost wrapper keeps the old deterministic idempotency key as a lookup
-- anchor. A changed amount receives a new key only after the old order is
-- proven to have failed before broadcast (no signature, broadcast timestamp,
-- or submit timestamp). Any ambiguous signed/broadcast attempt fails closed.
CREATE OR REPLACE FUNCTION public.sniper_live_boost_listing_order_prepare_v2(
  p_telegram_id bigint,
  p_client_order_id uuid,
  p_legacy_client_order_id uuid,
  p_mint text,
  p_side text,
  p_amount numeric,
  p_amount_unit text
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_legacy_order sniper.live_orders%rowtype;
  v_effective_client_order_id uuid := p_client_order_id;
BEGIN
  IF p_telegram_id IS NULL OR p_client_order_id IS NULL
     OR p_legacy_client_order_id IS NULL OR p_client_order_id = p_legacy_client_order_id
     OR p_mint IS NULL
     OR p_side IS DISTINCT FROM 'buy' OR p_amount_unit IS DISTINCT FROM 'sol'
     OR p_amount IS NULL OR p_amount <= 0 THEN
    RAISE EXCEPTION 'boost_listing_invalid_order_request';
  END IF;

  -- Serialize Boost preparations for this account with the same row lock
  -- acquired by sniper_live_order_prepare before it checks pending BUYs.
  PERFORM 1
    FROM sniper.user_settings
   WHERE telegram_id = p_telegram_id
   FOR UPDATE;

  SELECT *
    INTO v_legacy_order
    FROM sniper.live_orders
   WHERE client_order_id = p_legacy_client_order_id;

  IF FOUND THEN
    IF v_legacy_order.telegram_id IS DISTINCT FROM p_telegram_id
       OR v_legacy_order.mint IS DISTINCT FROM p_mint
       OR v_legacy_order.side IS DISTINCT FROM 'buy' THEN
      RAISE EXCEPTION 'boost_prior_order_identity_mismatch';
    END IF;

    IF v_legacy_order.status = 'failed' THEN
      IF v_legacy_order.signature IS NOT NULL
         OR v_legacy_order.broadcast_started_at IS NOT NULL
         OR v_legacy_order.submitted_at IS NOT NULL THEN
        RAISE EXCEPTION 'boost_prior_order_execution_ambiguous';
      END IF;
      -- A failed prepared order with no broadcast evidence is safe to replace.
      -- Keep the amount-versioned p_client_order_id.
    ELSIF v_legacy_order.amount = p_amount
       AND v_legacy_order.amount_unit = p_amount_unit THEN
      -- Exact retry: preserve the old key and let the existing order state
      -- decide whether execution may continue or must be reconciled.
      v_effective_client_order_id := p_legacy_client_order_id;
    ELSE
      RAISE EXCEPTION 'boost_prior_order_not_safely_retryable';
    END IF;
  END IF;

  IF EXISTS (
    SELECT 1
      FROM sniper.live_orders o
     WHERE o.telegram_id = p_telegram_id
       AND o.mint = p_mint
       AND o.side = 'buy'
       AND o.status = 'failed'
       AND (o.signature IS NOT NULL
         OR o.broadcast_started_at IS NOT NULL
         OR o.submitted_at IS NOT NULL)
  ) THEN
    RAISE EXCEPTION 'boost_prior_order_execution_ambiguous';
  END IF;

  RETURN public.sniper_live_boost_listing_order_prepare(
    p_telegram_id, v_effective_client_order_id, p_mint,
    p_side, p_amount, p_amount_unit
  );
END
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_boost_listing_order_prepare_v2(bigint,uuid,uuid,text,text,numeric,text)
  FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_boost_listing_order_prepare_v2(bigint,uuid,uuid,text,text,numeric,text)
  TO service_role;
