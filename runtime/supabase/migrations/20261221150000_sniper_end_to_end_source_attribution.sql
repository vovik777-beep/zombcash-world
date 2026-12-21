-- Durable source provenance from discovery candidate to Live order and position.
-- Existing rows remain explicitly legacy/unattributed; no historical source is guessed.
ALTER TABLE sniper.live_orders
  ADD COLUMN IF NOT EXISTS source_attribution jsonb NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE sniper.positions
  ADD COLUMN IF NOT EXISTS source_attribution jsonb NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE sniper.boost_paper_positions
  ADD COLUMN IF NOT EXISTS source_keys text[] NOT NULL DEFAULT '{}',
  ADD COLUMN IF NOT EXISTS source_attribution jsonb NOT NULL DEFAULT '{}'::jsonb;

CREATE OR REPLACE FUNCTION public.sniper_live_order_set_source_attribution(
  p_order_id uuid,
  p_source_attribution jsonb
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_status text;
  v_side text;
BEGIN
  IF p_order_id IS NULL OR p_source_attribution IS NULL
     OR pg_catalog.jsonb_typeof(p_source_attribution) <> 'object'
     OR pg_catalog.pg_column_size(p_source_attribution) > 16384 THEN
    RAISE EXCEPTION 'invalid_live_source_attribution';
  END IF;
  SELECT status, side INTO v_status, v_side FROM sniper.live_orders WHERE id = p_order_id FOR UPDATE;
  IF NOT FOUND OR v_status <> 'prepared' OR v_side <> 'buy' THEN RETURN false; END IF;
  UPDATE sniper.live_orders
     SET source_attribution = p_source_attribution, updated_at = pg_catalog.now()
   WHERE id = p_order_id AND status = 'prepared' AND side = 'buy';
  RETURN FOUND;
END;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_live_position_copy_source_attribution()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
BEGIN
  IF NEW.entry_order_id IS NOT NULL THEN
    SELECT COALESCE(o.source_attribution, '{}'::jsonb)
      INTO NEW.source_attribution
      FROM sniper.live_orders o
     WHERE o.id = NEW.entry_order_id
       AND o.side = 'buy'
       AND o.telegram_id = NEW.telegram_id
       AND o.wallet_id = NEW.wallet_id;
    NEW.source_attribution := COALESCE(NEW.source_attribution, '{}'::jsonb);
  END IF;
  RETURN NEW;
END;
$function$;

DROP TRIGGER IF EXISTS sniper_live_position_source_attribution ON sniper.positions;
CREATE TRIGGER sniper_live_position_source_attribution
BEFORE INSERT ON sniper.positions
FOR EACH ROW EXECUTE FUNCTION public.sniper_live_position_copy_source_attribution();

REVOKE ALL ON FUNCTION public.sniper_live_order_set_source_attribution(uuid,jsonb)
  FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_order_set_source_attribution(uuid,jsonb) TO service_role;
REVOKE ALL ON FUNCTION public.sniper_live_position_copy_source_attribution()
  FROM PUBLIC, anon, authenticated;
