CREATE OR REPLACE FUNCTION sniper.live_effective_open_limit(
  p_telegram_id bigint,
  p_configured integer
)
RETURNS integer
LANGUAGE sql
STABLE
SET search_path TO ''
AS $function$
  -- The configured account limit is authoritative. Revisit dynamic PnL-based
  -- capacity adjustments during the next strategy review.
  SELECT greatest(1, coalesce(p_configured, 1));
$function$;
