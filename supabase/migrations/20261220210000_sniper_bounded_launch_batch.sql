-- Bound launch persistence to the same small transaction size as trade ingestion.
-- Existing per-event validation and deduplication remain in sniper_launch_upsert.

CREATE OR REPLACE FUNCTION public.sniper_launch_upsert_batch(p_events jsonb)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path TO ''
AS $function$
DECLARE
  v_event jsonb;
  v_count integer := 0;
BEGIN
  IF p_events IS NULL OR pg_catalog.jsonb_typeof(p_events) <> 'array' THEN
    RAISE EXCEPTION 'invalid_sniper_launch_batch';
  END IF;
  IF pg_catalog.jsonb_array_length(p_events) NOT BETWEEN 1 AND 16 THEN
    RAISE EXCEPTION 'invalid_sniper_launch_batch_size';
  END IF;
  FOR v_event IN
    SELECT e.value
    FROM pg_catalog.jsonb_array_elements(p_events) WITH ORDINALITY AS e(value, ord)
    ORDER BY e.ord
  LOOP
    PERFORM public.sniper_launch_upsert(v_event);
    v_count := v_count + 1;
  END LOOP;
  RETURN pg_catalog.jsonb_build_object('accepted', v_count);
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_launch_upsert_batch(jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_launch_upsert_batch(jsonb) TO service_role;
NOTIFY pgrst, 'reload schema';
