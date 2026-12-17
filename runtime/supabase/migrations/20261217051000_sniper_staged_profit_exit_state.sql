-- Persist staged take-profit progress independently of mutable position quantity.
ALTER TABLE sniper.positions
  ADD COLUMN IF NOT EXISTS exit_stage smallint NOT NULL DEFAULT 0;

ALTER TABLE sniper.positions
  DROP CONSTRAINT IF EXISTS positions_exit_stage_check;
ALTER TABLE sniper.positions
  ADD CONSTRAINT positions_exit_stage_check CHECK (exit_stage BETWEEN 0 AND 2);

CREATE OR REPLACE FUNCTION public.sniper_live_position_exit_stages()
RETURNS TABLE(position_id uuid, exit_stage smallint)
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $function$
  SELECT p.id, p.exit_stage
  FROM sniper.positions p
  WHERE p.status IN ('open', 'parked')
    AND p.quantity > 0;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_live_position_advance_exit_stage(
  p_position_id uuid,
  p_expected_stage smallint
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_rows integer;
BEGIN
  IF p_expected_stage NOT IN (0, 1) THEN
    RETURN false;
  END IF;

  -- Idempotent acknowledgement: a committed update may have lost its HTTP
  -- response, so a retry must not mistake the already-advanced stage for failure.
  IF EXISTS (
    SELECT 1 FROM sniper.positions
    WHERE id = p_position_id
      AND exit_stage = p_expected_stage + 1
      AND status IN ('open', 'parked')
      AND quantity > 0
  ) THEN
    RETURN true;
  END IF;

  UPDATE sniper.positions
     SET exit_stage = p_expected_stage + 1,
         updated_at = pg_catalog.now()
   WHERE id = p_position_id
     AND exit_stage = p_expected_stage
     AND status IN ('open', 'parked')
     AND quantity > 0;

  GET DIAGNOSTICS v_rows = ROW_COUNT;
  RETURN v_rows = 1;
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_position_exit_stages() FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.sniper_live_position_advance_exit_stage(uuid, smallint) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_position_exit_stages() TO service_role;
GRANT EXECUTE ON FUNCTION public.sniper_live_position_advance_exit_stage(uuid, smallint) TO service_role;
