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


-- Per-user claim prevents the same CREATE from being re-enqueued on every
-- worker tick. A short lease recovers a worker crash; deterministic order IDs
-- keep retries idempotent in the canonical Live order table.
CREATE TABLE IF NOT EXISTS sniper.pre_launch_create_claims (
  create_id bigint NOT NULL REFERENCES sniper.pre_launch_create_events(id) ON DELETE CASCADE,
  telegram_id bigint NOT NULL,
  claimed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  completed_at timestamptz,
  order_id uuid,
  PRIMARY KEY (create_id, telegram_id)
);
ALTER TABLE sniper.pre_launch_create_claims ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON sniper.pre_launch_create_claims FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE ON sniper.pre_launch_create_claims TO service_role;

CREATE OR REPLACE FUNCTION public.sniper_pre_launch_ready_targets(p_limit integer DEFAULT 20)
RETURNS TABLE(
  create_id bigint, mint text, creation_signature text, creation_slot bigint,
  bonding_curve text, creator text, attribution jsonb,
  telegram_id bigint, max_trade_sol numeric
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
BEGIN
  RETURN QUERY
  WITH eligible AS (
    SELECT e.id AS create_id, e.mint, e.creation_signature, e.creation_slot,
           e.bonding_curve, e.creator, e.attribution,
           u.telegram_id, u.max_trade_sol
    FROM sniper.pre_launch_create_events e
    JOIN sniper.user_settings u
      ON u.enabled IS TRUE AND u.mode='live' AND u.live_armed IS TRUE
    JOIN LATERAL (
      SELECT w.id FROM sniper.wallets w
      WHERE w.telegram_id=u.telegram_id
        AND w.status='active' AND w.custody_mode='managed'
        AND w.vault_secret_id IS NOT NULL
      ORDER BY w.created_at DESC LIMIT 1
    ) w ON TRUE
    WHERE e.status IN ('curve_ready','queued')
      AND e.received_at >= clock_timestamp()-interval '10 minutes'
      AND u.max_trade_sol > 0
      -- Exclude completed claims and leases still owned by another worker.
      -- This avoids a permanently full first page starving later Live users.
      AND NOT EXISTS (
        SELECT 1
        FROM sniper.pre_launch_create_claims existing
        WHERE existing.create_id=e.id
          AND existing.telegram_id=u.telegram_id
          AND (
            existing.completed_at IS NOT NULL
            OR existing.claimed_at >= clock_timestamp()-interval '30 seconds'
          )
      )
    ORDER BY e.received_at, e.id, u.telegram_id
    LIMIT greatest(1,least(coalesce(p_limit,20),100))
  ), claimed AS (
    INSERT INTO sniper.pre_launch_create_claims(create_id,telegram_id)
    SELECT e.create_id,e.telegram_id FROM eligible e
    ON CONFLICT (create_id,telegram_id) DO UPDATE
      SET claimed_at=clock_timestamp()
      WHERE sniper.pre_launch_create_claims.completed_at IS NULL
        AND sniper.pre_launch_create_claims.claimed_at < clock_timestamp()-interval '30 seconds'
    RETURNING create_id,telegram_id
  )
  SELECT e.create_id,e.mint,e.creation_signature,e.creation_slot,
         e.bonding_curve,e.creator,e.attribution,e.telegram_id,e.max_trade_sol
  FROM eligible e JOIN claimed c USING(create_id,telegram_id);
END;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_pre_launch_claim_complete(
  p_create_id bigint, p_telegram_id bigint, p_order_id uuid DEFAULT NULL
) RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
BEGIN
  UPDATE sniper.pre_launch_create_claims
  SET completed_at=clock_timestamp(), order_id=p_order_id
  WHERE create_id=p_create_id AND telegram_id=p_telegram_id
    AND completed_at IS NULL;
  RETURN FOUND;
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_pre_launch_claim_complete(bigint,bigint,uuid)
  FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_pre_launch_claim_complete(bigint,bigint,uuid)
  TO service_role;

NOTIFY pgrst, 'reload schema';
COMMIT;
