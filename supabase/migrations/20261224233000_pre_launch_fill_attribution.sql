-- Store confirmed CREATE-slot / Block0 classification on Pre-Launch order attribution.
BEGIN;
SET LOCAL lock_timeout='3s';

CREATE OR REPLACE FUNCTION public.sniper_live_order_update_pre_launch_fill_attribution(
  p_order_id uuid,
  p_fill_attribution jsonb
) RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_order sniper.live_orders%rowtype;
BEGIN
  IF p_order_id IS NULL
     OR p_fill_attribution IS NULL
     OR pg_catalog.jsonb_typeof(p_fill_attribution) <> 'object'
     OR pg_catalog.pg_column_size(p_fill_attribution) > 4096 THEN
    RAISE EXCEPTION 'invalid_pre_launch_fill_attribution';
  END IF;

  SELECT * INTO v_order
  FROM sniper.live_orders
  WHERE id = p_order_id
  FOR UPDATE;

  IF NOT FOUND OR v_order.side <> 'buy'
     OR v_order.status <> 'confirmed'
     OR coalesce(v_order.source_attribution->>'strategy','') <> 'pre_launch_entry' THEN
    RETURN false;
  END IF;

  UPDATE sniper.live_orders
  SET source_attribution = coalesce(source_attribution,'{}'::jsonb)
                           || p_fill_attribution,
      updated_at = pg_catalog.now()
  WHERE id = p_order_id;

  RETURN FOUND;
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_order_update_pre_launch_fill_attribution(uuid,jsonb)
  FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_order_update_pre_launch_fill_attribution(uuid,jsonb)
  TO service_role;

NOTIFY pgrst, 'reload schema';
COMMIT;
