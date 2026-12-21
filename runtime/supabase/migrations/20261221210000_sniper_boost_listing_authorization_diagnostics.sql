-- Preserve strict Boost / Listing authorization while identifying the exact
-- reason a last-mile prepare request is rejected. No freshness, sizing, slot,
-- Mayhem, wallet, or idempotency guard is relaxed.
CREATE OR REPLACE FUNCTION public.sniper_live_boost_listing_order_prepare(
  p_telegram_id bigint, p_client_order_id uuid, p_mint text,
  p_side text, p_amount numeric, p_amount_unit text
)
RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $function$
DECLARE
  result jsonb;
  v_authorized_amount numeric;
BEGIN
  IF p_side IS DISTINCT FROM 'buy' OR p_amount_unit IS DISTINCT FROM 'sol' THEN
    RAISE EXCEPTION 'boost_listing_invalid_order_request';
  END IF;

  SELECT b.max_trade_sol
    INTO v_authorized_amount
  FROM public.sniper_live_boost_listing_entry_candidates() b
  WHERE b.telegram_id=p_telegram_id
    AND b.mint=p_mint
  LIMIT 1;

  IF NOT FOUND THEN
    RAISE EXCEPTION 'boost_listing_candidate_not_currently_authorized';
  END IF;

  IF v_authorized_amount IS DISTINCT FROM p_amount THEN
    RAISE EXCEPTION 'boost_listing_amount_mismatch';
  END IF;

  PERFORM pg_catalog.set_config('app.sniper_boost_listing_authorized','on',true);
  result := public.sniper_live_order_prepare(
    p_telegram_id,p_client_order_id,p_mint,p_side,p_amount,p_amount_unit
  );
  RETURN result;
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_boost_listing_order_prepare(bigint,uuid,text,text,numeric,text)
  FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_boost_listing_order_prepare(bigint,uuid,text,text,numeric,text)
  TO service_role;

NOTIFY pgrst, 'reload schema';
