-- Reduce Pre-Launch database pressure without changing BUY eligibility.
-- Ready-target selection no longer mutates stale rows on every worker poll.
-- Stale rows are marked/reaped by the scheduled batch prune instead.
BEGIN;
SET LOCAL lock_timeout='3s';

CREATE INDEX IF NOT EXISTS pre_launch_create_events_received_idx
  ON sniper.pre_launch_create_events (received_at, id);

CREATE OR REPLACE FUNCTION public.sniper_pre_launch_ready_targets(p_limit integer DEFAULT 20)
RETURNS TABLE(create_id bigint, mint text, creation_signature text, creation_slot bigint, bonding_curve text, creator text, attribution jsonb, telegram_id bigint, max_trade_sol numeric)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
BEGIN
  RETURN QUERY
  WITH eligible AS (
    SELECT e.id AS create_id, e.mint, e.creation_signature, e.creation_slot,
           e.bonding_curve, e.creator,
           coalesce(e.attribution, '{}'::jsonb) ||
             jsonb_build_object('exclude_mayhem', coalesce(u.exclude_mayhem, true)) AS attribution,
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
      AND e.received_at >= clock_timestamp()-interval '15 seconds'
      AND u.max_trade_sol > 0
      AND NOT EXISTS (
        SELECT 1 FROM sniper.pre_launch_create_claims existing
        WHERE existing.create_id=e.id AND existing.telegram_id=u.telegram_id
          AND (existing.completed_at IS NOT NULL
               OR existing.claimed_at >= clock_timestamp()-interval '30 seconds')
      )
    ORDER BY e.received_at, e.id, u.telegram_id
    LIMIT greatest(1,least(coalesce(p_limit,20),100))
  ), claimed AS (
    INSERT INTO sniper.pre_launch_create_claims AS plc(create_id,telegram_id)
    SELECT eligible.create_id,eligible.telegram_id FROM eligible
    ON CONFLICT ON CONSTRAINT pre_launch_create_claims_pkey DO UPDATE
      SET claimed_at=clock_timestamp()
      WHERE plc.completed_at IS NULL
        AND plc.claimed_at < clock_timestamp()-interval '30 seconds'
    RETURNING plc.create_id AS claimed_create_id, plc.telegram_id AS claimed_telegram_id
  )
  SELECT e.create_id,e.mint,e.creation_signature,e.creation_slot,
         e.bonding_curve,e.creator,e.attribution,e.telegram_id,e.max_trade_sol
  FROM eligible e JOIN claimed c
    ON c.claimed_create_id=e.create_id AND c.claimed_telegram_id=e.telegram_id;
END;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_pre_launch_create_events_prune(p_limit integer DEFAULT 500)
RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_deleted integer := 0;
BEGIN
  UPDATE sniper.pre_launch_create_events e
  SET status='rejected',
      confirmation_error='stale_over_15s',
      updated_at=clock_timestamp()
  WHERE e.status IN ('observed','queued','curve_ready')
    AND e.received_at < clock_timestamp()-interval '15 seconds';

  DELETE FROM sniper.pre_launch_create_claims c
  USING sniper.pre_launch_create_events e
  WHERE e.id=c.create_id
    AND e.status='rejected'
    AND e.received_at < clock_timestamp()-interval '15 seconds';

  WITH victims AS (
    SELECT e.ctid
    FROM sniper.pre_launch_create_events e
    WHERE e.received_at < clock_timestamp()-interval '24 hours'
    ORDER BY e.received_at ASC,e.id ASC
    LIMIT greatest(1,least(coalesce(p_limit,500),500))
  )
  DELETE FROM sniper.pre_launch_create_events e
  USING victims v
  WHERE e.ctid=v.ctid;

  GET DIAGNOSTICS v_deleted=ROW_COUNT;
  RETURN v_deleted;
END;
$function$;

COMMIT;
