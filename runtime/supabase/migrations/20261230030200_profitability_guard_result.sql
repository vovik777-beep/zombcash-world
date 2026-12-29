-- Report an expected risk rejection as data, not an HTTP/PostgREST exception.
-- The existing setter remains the authoritative locked pre-signing check.
CREATE OR REPLACE FUNCTION public.sniper_live_order_set_source_attribution_v2(p_order_id uuid, p_source_attribution jsonb)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY INVOKER
 SET search_path TO ''
AS $function$
BEGIN
  IF public.sniper_live_order_set_source_attribution(p_order_id,p_source_attribution) IS TRUE THEN
    RETURN jsonb_build_object('accepted',true);
  END IF;
  RETURN jsonb_build_object('accepted',false,'errorCode','live_source_attribution_persist_failed');
EXCEPTION WHEN raise_exception THEN
  IF SQLERRM = 'live_profitability_lane_capacity' THEN
    RETURN jsonb_build_object('accepted',false,'errorCode','live_profitability_lane_capacity');
  END IF;
  RAISE;
END;
$function$;
REVOKE ALL ON FUNCTION public.sniper_live_order_set_source_attribution_v2(uuid,jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.sniper_live_order_set_source_attribution_v2(uuid,jsonb) TO service_role;
