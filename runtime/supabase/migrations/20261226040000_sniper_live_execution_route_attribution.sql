-- Update only the actual execution route after broadcast has begun.
-- Source keys/details remain immutable after preparation.
BEGIN;
SET LOCAL lock_timeout='2s';
SET LOCAL statement_timeout='10s';

CREATE OR REPLACE FUNCTION public.sniper_live_order_set_execution_route(
  p_order_id uuid,
  p_execution_route text
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_route text := pg_catalog.lower(pg_catalog.btrim(coalesce(p_execution_route, '')));
BEGIN
  IF p_order_id IS NULL OR v_route NOT IN (
    'jupiter', 'pumpportal_fallback', 'first_launch_pumpportal', 'pumpportal'
  ) THEN
    RETURN false;
  END IF;

  UPDATE sniper.live_orders
     SET source_attribution = pg_catalog.jsonb_set(
           coalesce(source_attribution, '{}'::jsonb),
           '{execution_route}',
           pg_catalog.to_jsonb(v_route),
           true
         ),
         updated_at = pg_catalog.now()
   WHERE id = p_order_id
     AND side = 'buy'
     AND status = 'broadcasting'
     AND source_attribution <> '{}'::jsonb
     AND source_attribution ? 'candidate_feed';

  RETURN FOUND;
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_order_set_execution_route(uuid,text)
  FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_order_set_execution_route(uuid,text)
  TO service_role;
COMMIT;
