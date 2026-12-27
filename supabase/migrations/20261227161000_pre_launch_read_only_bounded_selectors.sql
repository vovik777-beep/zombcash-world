-- Read-only, bounded Pre-Launch polling RPCs.
-- The minute retention/prune job owns stale-row mutation; frequent worker polls
-- must not UPDATE inbox rows. Return the original receive timestamp so workers
-- can re-check TTL before every expensive RPC and immediately before broadcast.
BEGIN;
SET LOCAL lock_timeout='3s';

CREATE OR REPLACE FUNCTION public.sniper_pre_launch_create_pending_v2(p_limit integer DEFAULT 20)
RETURNS TABLE(
  mint text,
  creation_signature text,
  creation_slot bigint,
  bonding_curve text,
  received_at_ms bigint
)
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $function$
  SELECT e.mint,
         e.creation_signature,
         e.creation_slot,
         e.bonding_curve,
         (extract(epoch FROM e.received_at) * 1000)::bigint AS received_at_ms
    FROM sniper.pre_launch_create_events e
   WHERE e.status='observed'
     AND e.received_at >= clock_timestamp()-interval '15 seconds'
   ORDER BY e.received_at DESC,e.id DESC
   LIMIT greatest(1,least(coalesce(p_limit,20),20));
$function$;

CREATE OR REPLACE FUNCTION public.sniper_pre_launch_ready_targets_v2(p_limit integer DEFAULT 20)
RETURNS TABLE(
  create_id bigint,
  mint text,
  creation_signature text,
  creation_slot bigint,
  bonding_curve text,
  creator text,
  attribution jsonb,
  telegram_id bigint,
  max_trade_sol numeric,
  received_at_ms bigint
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
BEGIN
  RETURN QUERY
  WITH eligible AS (
    SELECT e.id AS create_id,
           e.mint,
           e.creation_signature,
           e.creation_slot,
           e.bonding_curve,
           e.creator,
           coalesce(e.attribution, '{}'::jsonb) ||
             jsonb_build_object('exclude_mayhem', coalesce(u.exclude_mayhem, true)) AS attribution,
           u.telegram_id,
           u.max_trade_sol,
           (extract(epoch FROM e.received_at) * 1000)::bigint AS received_at_ms,
           e.received_at
      FROM sniper.pre_launch_create_events e
      JOIN sniper.user_settings u
        ON u.enabled IS TRUE AND u.mode='live' AND u.live_armed IS TRUE
      JOIN LATERAL (
        SELECT w.id
          FROM sniper.wallets w
         WHERE w.telegram_id=u.telegram_id
           AND w.status='active' AND w.custody_mode='managed'
           AND w.vault_secret_id IS NOT NULL
         ORDER BY w.created_at DESC
         LIMIT 1
      ) w ON TRUE
     WHERE e.status IN ('curve_ready','queued')
       AND e.received_at >= clock_timestamp()-interval '15 seconds'
       AND u.max_trade_sol > 0
       AND NOT EXISTS (
         SELECT 1
           FROM sniper.pre_launch_create_claims existing
          WHERE existing.create_id=e.id
            AND existing.telegram_id=u.telegram_id
            AND (existing.completed_at IS NOT NULL
                 OR existing.claimed_at >= clock_timestamp()-interval '30 seconds')
       )
     ORDER BY e.received_at DESC,e.id DESC,u.telegram_id
     LIMIT greatest(1,least(coalesce(p_limit,20),20))
  ), claimed AS (
    INSERT INTO sniper.pre_launch_create_claims AS plc(create_id,telegram_id)
    SELECT eligible.create_id,eligible.telegram_id
      FROM eligible
    ON CONFLICT ON CONSTRAINT pre_launch_create_claims_pkey DO UPDATE
      SET claimed_at=clock_timestamp()
      WHERE plc.completed_at IS NULL
        AND plc.claimed_at < clock_timestamp()-interval '30 seconds'
    RETURNING plc.create_id AS claimed_create_id,
              plc.telegram_id AS claimed_telegram_id
  )
  SELECT e.create_id,
         e.mint,
         e.creation_signature,
         e.creation_slot,
         e.bonding_curve,
         e.creator,
         e.attribution,
         e.telegram_id,
         e.max_trade_sol,
         e.received_at_ms
    FROM eligible e
    JOIN claimed c
      ON c.claimed_create_id=e.create_id
     AND c.claimed_telegram_id=e.telegram_id
   ORDER BY e.received_at DESC,e.create_id DESC,e.telegram_id;
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_pre_launch_create_pending_v2(integer) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_pre_launch_create_pending_v2(integer) TO service_role;
REVOKE ALL ON FUNCTION public.sniper_pre_launch_ready_targets_v2(integer) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_pre_launch_ready_targets_v2(integer) TO service_role;
NOTIFY pgrst, 'reload schema';

COMMIT;
