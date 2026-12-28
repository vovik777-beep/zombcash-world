-- Pre-Launch-only admission and read-only market prefilter.
-- All canonical locked order checks and the final momentum gate remain in place.
BEGIN;
SET LOCAL lock_timeout='2s';
SET LOCAL statement_timeout='15s';

CREATE OR REPLACE FUNCTION sniper.pre_launch_admissible_users()
RETURNS TABLE(telegram_id bigint,wallet_id uuid,max_trade_sol numeric,exclude_mayhem boolean,free_slots integer)
LANGUAGE sql STABLE SECURITY INVOKER SET search_path TO ''
AS $function$
  SELECT z.telegram_id,z.wallet_id,z.max_trade_sol,z.exclude_mayhem,z.free_slots
  FROM (
    SELECT u.telegram_id,w.id AS wallet_id,u.max_trade_sol,
           coalesce(u.exclude_mayhem,true) AS exclude_mayhem,
           (u.max_open_positions -
              (SELECT count(*) FROM sniper.positions p
               WHERE p.telegram_id=u.telegram_id AND p.wallet_id=w.id
                 AND p.status IN ('buy_pending','open','sell_pending')) -
              (SELECT count(*) FROM sniper.live_orders o
               WHERE o.telegram_id=u.telegram_id AND o.side='buy'
                 AND (o.status IN ('prepared','broadcasting','submitted','unknown')
                   OR (o.status='confirmed' AND NOT EXISTS (
                       SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id
                   ))))
           )::integer AS free_slots
    FROM sniper.user_settings u
    JOIN LATERAL (
      SELECT w.id FROM sniper.wallets w
      WHERE w.telegram_id=u.telegram_id AND w.status='active'
        AND w.custody_mode='managed' AND w.vault_secret_id IS NOT NULL
      ORDER BY w.created_at DESC LIMIT 1
    ) w ON TRUE
    WHERE u.enabled IS TRUE AND u.mode='live' AND u.live_armed IS TRUE
      AND u.live_confirmed_at IS NOT NULL AND u.max_trade_sol > 0
      AND EXISTS (
        SELECT 1 FROM public.sniper_smart_money_source_settings s
        WHERE s.singleton AND (s.discovery_sources #>> '{pre_launch_entry,enabled}')='true'
      )
  ) z WHERE z.free_slots > 0;
$function$;
REVOKE ALL ON FUNCTION sniper.pre_launch_admissible_users() FROM PUBLIC,anon,authenticated;

-- No identifiers or settings disclosed; service-role only.
CREATE OR REPLACE FUNCTION public.sniper_pre_launch_admission()
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO ''
AS $function$
  SELECT EXISTS (SELECT 1 FROM sniper.pre_launch_admissible_users());
$function$;
REVOKE ALL ON FUNCTION public.sniper_pre_launch_admission() FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_pre_launch_admission() TO service_role;

-- Same exact predicates as sniper_live_pre_launch_order_prepare; this is an
-- early, read-only optimization. Final prepare still evaluates both windows
-- under the existing Live lifecycle before creating an order.
CREATE OR REPLACE FUNCTION sniper.pre_launch_market_signal(p_mint text,p_creator text,p_check_at timestamptz)
RETURNS TABLE(independent_buyers_5s integer,independent_buy_sol_3s numeric)
LANGUAGE sql STABLE SECURITY INVOKER SET search_path TO ''
AS $function$
  SELECT count(DISTINCT t.trader)::integer,
         coalesce(sum(t.sol_amount) FILTER (WHERE t.event_at >= p_check_at-interval '3 seconds'),0)
  FROM sniper.token_trades t
  WHERE t.mint=p_mint AND t.side='buy'
    AND t.trader IS NOT NULL AND t.trader <> ''
    AND t.trader IS DISTINCT FROM p_creator
    AND t.event_at BETWEEN p_check_at-interval '5 seconds' AND p_check_at
    AND t.received_at BETWEEN p_check_at-interval '5 seconds' AND p_check_at+interval '2 seconds'
    AND t.price_sol>0 AND t.sol_amount>0 AND t.token_amount>0;
$function$;
REVOKE ALL ON FUNCTION sniper.pre_launch_market_signal(text,text,timestamptz) FROM PUBLIC,anon,authenticated;

CREATE OR REPLACE FUNCTION public.sniper_pre_launch_create_upsert(p_mint text, p_creation_signature text, p_creation_slot bigint, p_bonding_curve text DEFAULT NULL::text, p_creator text DEFAULT NULL::text, p_event_source text DEFAULT 'shredstream'::text, p_received_at_ms bigint DEFAULT NULL::bigint, p_attribution jsonb DEFAULT '{}'::jsonb)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
DECLARE v_row sniper.pre_launch_create_events;
BEGIN
  IF p_mint !~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'
     OR coalesce(length(p_creation_signature),0) NOT BETWEEN 1 AND 128
     OR p_creation_slot IS NULL OR p_creation_slot <= 0
     OR coalesce(p_event_source,'') NOT IN ('shredstream','yellowstone','pumpdev','pumpportal','shrine') THEN
    RAISE EXCEPTION 'invalid_pre_launch_create_identity';
  END IF;

  -- A queued event never gains a new lifetime at persistence time.
  IF p_received_at_ms IS NOT NULL AND
      p_received_at_ms < (extract(epoch FROM clock_timestamp()-interval '15 seconds')*1000)::bigint THEN
    RETURN jsonb_build_object('ok',false,'reason','stale_over_15s');
  END IF;

  INSERT INTO sniper.pre_launch_create_events(
    mint, creation_signature, creation_slot, bonding_curve, creator,
    event_source, received_at, attribution
  ) VALUES (
    p_mint, p_creation_signature, p_creation_slot,
    nullif(p_bonding_curve,''), nullif(p_creator,''), p_event_source,
    CASE WHEN p_received_at_ms BETWEEN
      (extract(epoch FROM clock_timestamp()-interval '10 minutes')*1000)::bigint
      AND (extract(epoch FROM clock_timestamp()+interval '10 seconds')*1000)::bigint
      THEN to_timestamp(p_received_at_ms::double precision/1000)
      ELSE clock_timestamp() END,
    coalesce(p_attribution,'{}'::jsonb)
  )
  ON CONFLICT (mint, creation_signature) DO UPDATE SET
    bonding_curve = coalesce(sniper.pre_launch_create_events.bonding_curve, EXCLUDED.bonding_curve),
    creator = coalesce(sniper.pre_launch_create_events.creator, EXCLUDED.creator),
    attribution = sniper.pre_launch_create_events.attribution || EXCLUDED.attribution,
    updated_at = clock_timestamp()
  WHERE
    (sniper.pre_launch_create_events.bonding_curve IS NULL AND EXCLUDED.bonding_curve IS NOT NULL)
    OR (sniper.pre_launch_create_events.creator IS NULL AND EXCLUDED.creator IS NOT NULL)
    OR ((sniper.pre_launch_create_events.attribution || EXCLUDED.attribution)
        IS DISTINCT FROM sniper.pre_launch_create_events.attribution)
  RETURNING * INTO v_row;

  IF NOT FOUND THEN
    SELECT e.* INTO v_row
    FROM sniper.pre_launch_create_events e
    WHERE e.mint=p_mint AND e.creation_signature=p_creation_signature;
  END IF;

  RETURN jsonb_build_object(
    'ok', true, 'id', v_row.id, 'mint', v_row.mint,
    'creation_signature', v_row.creation_signature,
    'status', v_row.status, 'received_at', v_row.received_at
  );
END;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_pre_launch_create_pending(p_limit integer DEFAULT 100)
 RETURNS TABLE(mint text, creation_signature text, creation_slot bigint, bonding_curve text)
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
BEGIN
  -- Independent bounded cron owns expiry; never UPDATE the inbox in this poll.
  IF NOT public.sniper_pre_launch_admission() THEN RETURN; END IF;

  -- Newest-first keeps the freshest CREATEs at the front of a bounded batch.
  RETURN QUERY
  SELECT e.mint, e.creation_signature, e.creation_slot, e.bonding_curve
  FROM sniper.pre_launch_create_events e
  WHERE e.status = 'observed'
    AND e.received_at >= clock_timestamp() - interval '15 seconds'
  ORDER BY e.received_at DESC, e.id DESC
  LIMIT greatest(1, least(coalesce(p_limit, 8), 8));
END;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_pre_launch_ready_targets(p_limit integer DEFAULT 20)
 RETURNS TABLE(create_id bigint, mint text, creation_signature text, creation_slot bigint, bonding_curve text, creator text, attribution jsonb, telegram_id bigint, max_trade_sol numeric)
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
BEGIN
  RETURN QUERY
  -- Evaluate capacity and live confirmation once; this is only a hint,
  -- not an order reservation. The canonical locked order prepare is unchanged.
  WITH eligible_users AS MATERIALIZED (
    SELECT * FROM sniper.pre_launch_admissible_users()
  ), fresh AS MATERIALIZED (
    SELECT e.id, e.mint, e.creation_signature, e.creation_slot, e.bonding_curve,
           e.creator, e.attribution, e.received_at
    FROM sniper.pre_launch_create_events e
    WHERE e.status IN ('curve_ready','queued')
      AND e.received_at >= statement_timestamp()-interval '15 seconds'
      AND EXISTS (
        SELECT 1 FROM eligible_users u
        WHERE NOT EXISTS (
          SELECT 1 FROM sniper.pre_launch_create_claims c
          WHERE c.create_id=e.id AND c.telegram_id=u.telegram_id
            AND (c.completed_at IS NOT NULL
                 OR c.claimed_at >= statement_timestamp()-interval '30 seconds')
        )
      )
    ORDER BY e.received_at DESC,e.id DESC LIMIT 64
  ), market_ready AS MATERIALIZED (
    SELECT e.*
    FROM fresh e
    CROSS JOIN LATERAL sniper.pre_launch_market_signal(e.mint,e.creator,statement_timestamp()) s
    WHERE s.independent_buyers_5s >= 3 AND s.independent_buy_sol_3s >= 1
  ), ranked AS (
    SELECT e.id AS create_id, e.mint, e.creation_signature, e.creation_slot,
           e.bonding_curve, e.creator,
           coalesce(e.attribution, '{}'::jsonb) ||
             jsonb_build_object('exclude_mayhem',u.exclude_mayhem,
               'pre_launch_received_at_ms',(extract(epoch FROM e.received_at)*1000)::bigint) AS attribution,
           u.telegram_id,u.max_trade_sol,u.free_slots,
           row_number() OVER(PARTITION BY u.telegram_id ORDER BY e.received_at DESC,e.id DESC) AS user_rank,
           e.received_at
    FROM market_ready e CROSS JOIN eligible_users u
    WHERE NOT EXISTS (
        SELECT 1 FROM sniper.pre_launch_create_claims existing
        WHERE existing.create_id=e.id AND existing.telegram_id=u.telegram_id
          AND (existing.completed_at IS NOT NULL
               OR existing.claimed_at >= statement_timestamp()-interval '30 seconds')
    )
    AND NOT EXISTS (
        SELECT 1 FROM sniper.positions p
        WHERE p.telegram_id=u.telegram_id AND p.wallet_id=u.wallet_id AND p.mint=e.mint
          AND p.status IN ('buy_pending','open','sell_pending','parked')
    )
    AND NOT EXISTS (
        SELECT 1 FROM sniper.live_orders o
        WHERE o.telegram_id=u.telegram_id AND o.mint=e.mint AND o.side='buy'
          AND (o.status IN ('prepared','broadcasting','submitted','unknown')
            OR (o.status='confirmed' AND NOT EXISTS (
                SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id
            )))
    )
  ), eligible AS (
    SELECT r.*
    FROM ranked r
    WHERE r.user_rank <= r.free_slots
    ORDER BY r.received_at DESC,r.create_id DESC,r.telegram_id
    LIMIT greatest(1,least(coalesce(p_limit,4),4))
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
    ON c.claimed_create_id=e.create_id AND c.claimed_telegram_id=e.telegram_id
  ORDER BY e.received_at DESC,e.create_id DESC,e.telegram_id;
END;
$function$;


REVOKE ALL ON FUNCTION public.sniper_pre_launch_create_upsert(text,text,bigint,text,text,text,bigint,jsonb) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_pre_launch_create_upsert(text,text,bigint,text,text,text,bigint,jsonb) TO service_role;
REVOKE ALL ON FUNCTION public.sniper_pre_launch_create_pending(integer) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_pre_launch_create_pending(integer) TO service_role;
REVOKE ALL ON FUNCTION public.sniper_pre_launch_ready_targets(integer) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_pre_launch_ready_targets(integer) TO service_role;
COMMIT;
