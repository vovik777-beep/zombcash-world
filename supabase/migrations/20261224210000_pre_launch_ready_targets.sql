-- Return only confirmed, curve-ready CREATEs joined to explicitly armed Live
-- users with an active managed wallet. Service-role only; no token scoring.
BEGIN;
SET LOCAL lock_timeout='3s';

CREATE OR REPLACE FUNCTION public.sniper_pre_launch_ready_targets(p_limit integer DEFAULT 20)
RETURNS TABLE(
  create_id bigint,
  mint text,
  creation_signature text,
  creation_slot bigint,
  bonding_curve text,
  creator text,
  attribution jsonb,
  telegram_id bigint,
  max_trade_sol numeric
)
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $function$
  SELECT e.id, e.mint, e.creation_signature, e.creation_slot,
         e.bonding_curve, e.creator, e.attribution,
         u.telegram_id, u.max_trade_sol
  FROM sniper.pre_launch_create_events e
  JOIN sniper.user_settings u
    ON u.enabled IS TRUE
   AND u.mode = 'live'
   AND u.live_armed IS TRUE
  JOIN LATERAL (
    SELECT w.id
    FROM sniper.wallets w
    WHERE w.telegram_id = u.telegram_id
      AND w.status = 'active'
      AND w.custody_mode = 'managed'
      AND w.vault_secret_id IS NOT NULL
    ORDER BY w.created_at DESC
    LIMIT 1
  ) w ON TRUE
  WHERE e.status IN ('curve_ready','queued')
    AND e.received_at >= clock_timestamp() - interval '10 minutes'
    AND u.max_trade_sol > 0
  ORDER BY e.received_at ASC, e.id ASC, u.telegram_id ASC
  LIMIT greatest(1, least(coalesce(p_limit,20),100));
$function$;

REVOKE ALL ON FUNCTION public.sniper_pre_launch_ready_targets(integer)
  FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_pre_launch_ready_targets(integer)
  TO service_role;


CREATE OR REPLACE FUNCTION public.sniper_live_order_source_attribution_get(p_order_id uuid)
RETURNS jsonb
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $function$
  SELECT COALESCE(o.source_attribution, '{}'::jsonb)
  FROM sniper.live_orders o
  WHERE o.id = p_order_id;
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_order_source_attribution_get(uuid)
  FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_order_source_attribution_get(uuid)
  TO service_role;

NOTIFY pgrst, 'reload schema';
COMMIT;
