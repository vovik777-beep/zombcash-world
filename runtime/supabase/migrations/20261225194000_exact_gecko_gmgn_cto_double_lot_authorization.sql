-- Authorize the already-configured 2x lot only for the exact attributed
-- GeckoTerminal + GMGN CTO pair currently present in the Live MUX.
CREATE OR REPLACE FUNCTION public.sniper_live_exact_gecko_gmgn_cto_double_lot_allowed(
  p_telegram_id bigint,
  p_mint text,
  p_amount numeric
)
RETURNS boolean
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path TO ''
AS $function$
  SELECT EXISTS (
    SELECT 1
    FROM public.sniper_live_entry_candidates_mux_v2() c
    WHERE c.telegram_id = p_telegram_id
      AND c.mint = p_mint
      AND c.source_keys @> ARRAY['geckoterminal_new_pools','gmgn_cto']::text[]
      AND c.max_trade_sol > 0
      AND p_amount = c.max_trade_sol * 2
  );
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_exact_gecko_gmgn_cto_double_lot_allowed(bigint,text,numeric) FROM PUBLIC;

CREATE OR REPLACE FUNCTION public.sniper_live_boost_listing_order_prepare(
  p_telegram_id bigint,
  p_client_order_id uuid,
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
  result jsonb;
  v_base_amount numeric;
  v_double_lot boolean := false;
BEGIN
  IF p_side IS DISTINCT FROM 'buy' OR p_amount_unit IS DISTINCT FROM 'sol' THEN
    RAISE EXCEPTION 'boost_listing_invalid_order_request';
  END IF;

  SELECT b.max_trade_sol
    INTO v_base_amount
  FROM public.sniper_live_boost_listing_entry_candidates() b
  WHERE b.telegram_id=p_telegram_id
    AND b.mint=p_mint
  LIMIT 1;

  IF NOT FOUND THEN
    RAISE EXCEPTION 'boost_listing_candidate_not_currently_authorized';
  END IF;

  IF v_base_amount IS DISTINCT FROM p_amount THEN
    IF p_amount IS DISTINCT FROM v_base_amount * 2
       OR NOT public.sniper_live_exact_gecko_gmgn_cto_double_lot_allowed(
         p_telegram_id,p_mint,p_amount
       ) THEN
      RAISE EXCEPTION 'boost_listing_amount_mismatch';
    END IF;
    v_double_lot := true;
  END IF;

  IF v_double_lot THEN
    PERFORM pg_catalog.set_config('app.sniper_gecko_gmgn_cto_double_lot_authorized','on',true);
  END IF;
  PERFORM pg_catalog.set_config('app.sniper_boost_listing_authorized','on',true);

  result := public.sniper_live_order_prepare(
    p_telegram_id,p_client_order_id,p_mint,p_side,p_amount,p_amount_unit
  );
  RETURN result;
END;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_live_dex_order_prepare(
  p_telegram_id bigint,
  p_client_order_id uuid,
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
  result jsonb;
  cycle timestamptz;
  v_double_lot boolean := false;
BEGIN
  IF p_side IS DISTINCT FROM 'buy' OR p_amount_unit IS DISTINCT FROM 'sol' THEN
    RAISE EXCEPTION 'invalid_dex_buy_request';
  END IF;

  -- Serialize with every existing Pump/manual order prepare for this account.
  PERFORM 1 FROM sniper.user_settings s WHERE s.telegram_id=p_telegram_id FOR UPDATE;

  IF NOT public.sniper_live_dex_entry_allowed_v2(p_telegram_id,p_mint,p_amount) THEN
    IF NOT public.sniper_live_exact_gecko_gmgn_cto_double_lot_allowed(
      p_telegram_id,p_mint,p_amount
    ) THEN
      RAISE EXCEPTION 'dex_entry_not_authorized';
    END IF;
    v_double_lot := true;
  END IF;

  SELECT coalesce(max(p.closed_at),'epoch'::timestamptz) INTO cycle
  FROM sniper.positions p
  WHERE p.telegram_id=p_telegram_id AND p.mint=p_mint AND p.status='closed';

  PERFORM pg_catalog.set_config('app.sniper_first_buy_dex_route','on',true);
  IF v_double_lot THEN
    PERFORM pg_catalog.set_config('app.sniper_gecko_gmgn_cto_double_lot_authorized','on',true);
  END IF;

  result := public.sniper_live_order_prepare(
    p_telegram_id,p_client_order_id,p_mint,p_side,p_amount,p_amount_unit
  );
  INSERT INTO sniper.dex_entry_orders(order_id,telegram_id,mint,cycle_at)
  VALUES((result->>'orderId')::uuid,p_telegram_id,p_mint,cycle)
  ON CONFLICT(order_id) DO NOTHING;
  RETURN result;
END;
$function$;

-- The core order RPC remains the final authority. It permits at most 2x,
-- and only if a route wrapper verified the exact pair or the current MUX
-- independently confirms that exact pair for this mint and amount.
DO $migration$
DECLARE
  v_definition text;
  v_old text := 'IF p_amount>v_settings.max_trade_sol THEN RAISE EXCEPTION ''live_order_exceeds_max_trade''; END IF;';
  v_new text := E'IF p_amount > v_settings.max_trade_sol THEN\n'
    || E'    IF p_amount > v_settings.max_trade_sol * 2\n'
    || E'       OR (pg_catalog.current_setting(''app.sniper_gecko_gmgn_cto_double_lot_authorized'', true) IS DISTINCT FROM ''on''\n'
    || E'           AND NOT public.sniper_live_exact_gecko_gmgn_cto_double_lot_allowed(p_telegram_id,p_mint,p_amount)) THEN\n'
    || E'      RAISE EXCEPTION ''live_order_exceeds_max_trade'';\n'
    || E'    END IF;\n'
    || E'  END IF;';
  v_count integer;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_live_order_prepare(bigint,uuid,text,text,numeric,text)'::regprocedure
  ) INTO v_definition;

  v_count := pg_catalog.length(v_definition) - pg_catalog.length(pg_catalog.replace(v_definition,v_old,''));
  IF v_count <> pg_catalog.length(v_old) THEN
    RAISE EXCEPTION 'Expected exactly one core max-trade guard; refusing unsafe rewrite';
  END IF;

  v_definition := pg_catalog.replace(v_definition,v_old,v_new);
  EXECUTE v_definition;
END
$migration$;

COMMENT ON FUNCTION public.sniper_live_exact_gecko_gmgn_cto_double_lot_allowed(bigint,text,numeric) IS
  'True only when the current Live MUX contains this mint with both geckoterminal_new_pools and gmgn_cto and the requested amount is exactly 2x the candidate base lot.';
