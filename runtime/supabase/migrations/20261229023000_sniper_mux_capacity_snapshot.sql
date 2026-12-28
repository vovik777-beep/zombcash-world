-- Account capacity snapshot is advisory only; the existing locked order-prepare
-- RPCs remain the sole authority for reservations, balances and BUY execution.
-- Preserve post-#600 DEX effective limits and configured Pump/Boost limits exactly.
BEGIN;
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '15s';

CREATE OR REPLACE FUNCTION sniper.mux_capacity_snapshot()
RETURNS TABLE(configured_users bigint[], effective_users bigint[], has_effective_capacity boolean)
LANGUAGE sql STABLE SECURITY INVOKER
SET search_path TO ''
AS $snapshot$
  WITH eligible AS MATERIALIZED (
    SELECT s.telegram_id, s.max_open_positions
    FROM sniper.user_settings s
    WHERE s.mode='live' AND s.enabled IS TRUE AND s.live_armed IS TRUE
      AND s.live_confirmed_at IS NOT NULL
      AND EXISTS (
        SELECT 1 FROM sniper.wallets w
        WHERE w.telegram_id=s.telegram_id AND w.status='active'
          AND w.custody_mode='managed' AND w.vault_secret_id IS NOT NULL
      )
  ), capacity AS MATERIALIZED (
    SELECT e.telegram_id, e.max_open_positions,
      sniper.live_effective_open_limit(e.telegram_id,e.max_open_positions) AS effective_limit,
      (SELECT count(*) FROM sniper.positions p
       WHERE p.telegram_id=e.telegram_id
         AND p.status IN ('buy_pending','open','sell_pending'))
      + (SELECT count(*) FROM sniper.live_orders o
         WHERE o.telegram_id=e.telegram_id AND o.side='buy'
           AND o.status IN ('prepared','broadcasting','submitted','unknown'))
      + (SELECT count(*) FROM sniper.live_orders o
         WHERE o.telegram_id=e.telegram_id AND o.side='buy'
           AND o.status='confirmed' AND NOT EXISTS (
             SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id
           )) AS used_slots
    FROM eligible e
  )
  SELECT coalesce(array_agg(c.telegram_id ORDER BY c.telegram_id)
           FILTER (WHERE c.used_slots<c.max_open_positions), ARRAY[]::bigint[]),
         coalesce(array_agg(c.telegram_id ORDER BY c.telegram_id)
           FILTER (WHERE c.used_slots<c.effective_limit), ARRAY[]::bigint[]),
         coalesce(bool_or(c.used_slots<c.effective_limit),false)
  FROM capacity c
$snapshot$;
REVOKE ALL ON FUNCTION sniper.mux_capacity_snapshot() FROM PUBLIC, anon, authenticated, service_role;

-- Extract the live SQL definitions, changing exactly one capacity predicate per lane.
-- Standalone callers, including canonical order preparation, continue to use the
-- original exact capacity check via NULL. MUX alone passes its private snapshot.
-- This avoids duplicating strategy logic and fails closed if a migration drifted.
DO $lane_patch$
DECLARE
  v record;
  v_def text;
  v_inner text;
  v_wrapper text;
  v_count integer;
BEGIN
  FOR v IN SELECT * FROM (VALUES
    ('public.sniper_live_dex_entry_candidates', 'sniper.mux_dex_candidates', $anchor$AND (
    (SELECT count(*) FROM sniper.positions p
     WHERE p.telegram_id=s.telegram_id AND p.status IN ('buy_pending','open','sell_pending'))
    +
    (SELECT count(*) FROM sniper.live_orders o
     WHERE o.telegram_id=s.telegram_id AND o.side='buy'
       AND (o.status IN ('prepared','broadcasting','submitted','unknown')
         OR (o.status='confirmed' AND NOT EXISTS (
           SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id
         ))))
  )<sniper.live_effective_open_limit(s.telegram_id,s.max_open_positions)$anchor$),
    ('public.sniper_live_boost_listing_entry_candidates', 'sniper.mux_boost_candidates', $anchor$AND (
    SELECT count(*) FROM sniper.positions p
    WHERE p.telegram_id=s.telegram_id
      AND p.status IN ('buy_pending','open','sell_pending')
  ) + (
    SELECT count(*) FROM sniper.live_orders o
    WHERE o.telegram_id=s.telegram_id AND o.side='buy'
      AND (
        o.status IN ('prepared','broadcasting','submitted','unknown')
        OR (o.status='confirmed' AND NOT EXISTS (
          SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id
        ))
      )
  ) < s.max_open_positions$anchor$),
    ('sniper.legacy_live_entry_candidates_before_first_buy', 'sniper.mux_pump_candidates', $anchor$AND (
      (SELECT count(*) FROM sniper.positions p
       WHERE p.telegram_id=s.telegram_id
         AND p.status IN ('buy_pending','open','sell_pending'))
      +
      (SELECT count(*) FROM sniper.live_orders o
       WHERE o.telegram_id=s.telegram_id AND o.side='buy'
         AND (o.status IN ('prepared','broadcasting','submitted','unknown')
           OR (o.status='confirmed' AND NOT EXISTS (
             SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id
           )))
      )
    ) < s.max_open_positions$anchor$)
  ) AS lanes(original, internal, anchor)
  LOOP
    v_def := pg_catalog.pg_get_functiondef(pg_catalog.to_regprocedure(v.original || '()'));
    IF v_def IS NULL THEN RAISE EXCEPTION 'mux_lane_missing: %',v.original; END IF;
    IF pg_catalog.strpos(v_def, v.internal || '(NULL::bigint[])') > 0 THEN
      IF pg_catalog.to_regprocedure(v.internal || '(bigint[])') IS NULL THEN
        RAISE EXCEPTION 'mux_lane_wrapper_without_internal: %',v.original;
      END IF;
      CONTINUE;
    END IF;
    v_count := (pg_catalog.length(v_def)-pg_catalog.length(pg_catalog.replace(v_def,v.anchor,'')))/pg_catalog.length(v.anchor);
    IF v_count <> 1 OR pg_catalog.strpos(v_def,'AS $function$')=0
       OR pg_catalog.strpos(v_def,'LANGUAGE sql')=0
       OR pg_catalog.strpos(v_def,'SECURITY DEFINER')=0 THEN
      RAISE EXCEPTION 'mux_lane_anchor_mismatch: % (count=%)',v.original,v_count;
    END IF;
    v_inner := pg_catalog.replace(v_def,
      'CREATE OR REPLACE FUNCTION ' || v.original || '()',
      'CREATE OR REPLACE FUNCTION ' || v.internal || '(p_capacity_users bigint[])');
    IF v_inner=v_def THEN RAISE EXCEPTION 'mux_lane_header_mismatch: %',v.original; END IF;
    v_inner := pg_catalog.replace(v_inner,'SECURITY DEFINER','SECURITY INVOKER');
    v_inner := pg_catalog.replace(v_inner,v.anchor,
      'AND CASE WHEN p_capacity_users IS NULL THEN (' ||
      pg_catalog.substr(v.anchor,5) ||
      ') ELSE s.telegram_id=ANY(p_capacity_users) END');
    EXECUTE v_inner;
    EXECUTE pg_catalog.format('REVOKE ALL ON FUNCTION %s(bigint[]) FROM PUBLIC, anon, authenticated, service_role',v.internal);
    v_wrapper := pg_catalog.split_part(v_def,'AS $function$',1) ||
      'AS $function$ SELECT * FROM ' || v.internal || '(NULL::bigint[]); $function$';
    EXECUTE v_wrapper;
  END LOOP;
END;
$lane_patch$;

DO $mux_patch$
DECLARE
  v_def text;
  v_old text := $old$#variable_conflict use_column
BEGIN
  -- Same account-wide capacity calculation as all three existing entry lanes.
  -- Include unresolved BUYs, including confirmed orders without a fill.
  IF NOT EXISTS (
    SELECT 1
    FROM sniper.user_settings s
    WHERE s.mode='live' AND s.enabled IS TRUE AND s.live_armed IS TRUE
      AND s.live_confirmed_at IS NOT NULL
      AND EXISTS (
        SELECT 1 FROM sniper.wallets w
        WHERE w.telegram_id=s.telegram_id AND w.status='active'
          AND w.custody_mode='managed' AND w.vault_secret_id IS NOT NULL
      )
      AND (
        (SELECT count(*) FROM sniper.positions p
         WHERE p.telegram_id=s.telegram_id
           AND p.status IN ('buy_pending','open','sell_pending'))
        +
        (SELECT count(*) FROM sniper.live_orders o
         WHERE o.telegram_id=s.telegram_id AND o.side='buy'
           AND (o.status IN ('prepared','broadcasting','submitted','unknown')
             OR (o.status='confirmed' AND NOT EXISTS (
               SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id
             ))))
      ) < sniper.live_effective_open_limit(s.telegram_id,s.max_open_positions)
  ) THEN
    RETURN;
  END IF;
$old$;
  v_new text := $new$#variable_conflict use_column
DECLARE
  v_capacity_users bigint[];
  v_effective_users bigint[];
  v_has_effective_capacity boolean;
BEGIN
  SELECT s.configured_users,s.effective_users,s.has_effective_capacity
    INTO v_capacity_users,v_effective_users,v_has_effective_capacity
    FROM sniper.mux_capacity_snapshot() s;
  IF NOT coalesce(v_has_effective_capacity,false) THEN
    RETURN;
  END IF;
$new$;
BEGIN
  -- MUX bypasses only this pure forwarding wrapper, never a future policy gate.
  IF pg_catalog.split_part(pg_catalog.pg_get_functiondef('public.sniper_live_entry_candidates()'::regprocedure),'$function$',2)
      IS DISTINCT FROM $pump_wrapper$
BEGIN
 -- Standard Pump lane is independent of the accelerated First Launch switch.
 RETURN QUERY SELECT * FROM sniper.legacy_live_entry_candidates_before_first_buy();
END;
$pump_wrapper$ THEN
    RAISE EXCEPTION 'mux_pump_wrapper_policy_changed';
  END IF;
  SELECT pg_catalog.pg_get_functiondef('public.sniper_live_entry_candidates_mux_v2()'::regprocedure) INTO v_def;
  IF pg_catalog.strpos(v_def,'FROM sniper.mux_capacity_snapshot()') > 0 THEN
    IF pg_catalog.strpos(v_def,'FROM sniper.mux_dex_candidates(v_effective_users)')=0
      OR pg_catalog.strpos(v_def,'FROM sniper.mux_pump_candidates(v_capacity_users)')=0
      OR pg_catalog.strpos(v_def,'FROM sniper.mux_boost_candidates(v_capacity_users)')=0 THEN
      RAISE EXCEPTION 'mux_incomplete_existing_patch';
    END IF;
    RETURN;
  END IF;
  IF pg_catalog.strpos(v_def,v_old)=0
     OR pg_catalog.strpos(v_def,'FROM public.sniper_live_dex_entry_candidates() d')=0
     OR pg_catalog.strpos(v_def,'FROM public.sniper_live_entry_candidates() p')=0
     OR pg_catalog.strpos(v_def,'FROM public.sniper_live_boost_listing_entry_candidates() b')=0 THEN
    RAISE EXCEPTION 'mux_capacity_or_lane_anchor_mismatch';
  END IF;
  v_def := pg_catalog.replace(v_def,v_old,v_new);
  v_def := pg_catalog.replace(v_def,'FROM public.sniper_live_dex_entry_candidates() d','FROM sniper.mux_dex_candidates(v_effective_users) d');
  v_def := pg_catalog.replace(v_def,'FROM public.sniper_live_entry_candidates() p','FROM sniper.mux_pump_candidates(v_capacity_users) p');
  v_def := pg_catalog.replace(v_def,'FROM public.sniper_live_boost_listing_entry_candidates() b','FROM sniper.mux_boost_candidates(v_capacity_users) b');
  EXECUTE v_def;
END;
$mux_patch$;

-- Transactional equivalence and access checks. No order preparation or mutation.
DO $smoke$
DECLARE
  v_ok boolean;
  v_name text;
BEGIN
  WITH old_capacity AS MATERIALIZED (
    SELECT s.telegram_id,s.max_open_positions,
      sniper.live_effective_open_limit(s.telegram_id,s.max_open_positions) AS effective_limit,
      (SELECT count(*) FROM sniper.positions p WHERE p.telegram_id=s.telegram_id
        AND p.status IN ('buy_pending','open','sell_pending'))
      + (SELECT count(*) FROM sniper.live_orders o
        WHERE o.telegram_id=s.telegram_id AND o.side='buy'
          AND (o.status IN ('prepared','broadcasting','submitted','unknown')
            OR (o.status='confirmed' AND NOT EXISTS (
              SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id
            )))) AS used_slots
    FROM sniper.user_settings s
    WHERE s.mode='live' AND s.enabled IS TRUE AND s.live_armed IS TRUE
      AND s.live_confirmed_at IS NOT NULL
      AND EXISTS (
        SELECT 1 FROM sniper.wallets w WHERE w.telegram_id=s.telegram_id
          AND w.status='active' AND w.custody_mode='managed'
          AND w.vault_secret_id IS NOT NULL
      )
  ), expected AS (
    SELECT coalesce(array_agg(telegram_id ORDER BY telegram_id)
        FILTER (WHERE used_slots<max_open_positions),ARRAY[]::bigint[]) configured_users,
      coalesce(array_agg(telegram_id ORDER BY telegram_id)
        FILTER (WHERE used_slots<effective_limit),ARRAY[]::bigint[]) effective_users,
      coalesce(bool_or(used_slots<effective_limit),false) has_effective_capacity
    FROM old_capacity
  )
  SELECT (e.configured_users IS NOT DISTINCT FROM a.configured_users)
     AND (e.effective_users IS NOT DISTINCT FROM a.effective_users)
     AND (e.has_effective_capacity IS NOT DISTINCT FROM a.has_effective_capacity)
    INTO v_ok FROM expected e CROSS JOIN sniper.mux_capacity_snapshot() a;
  IF v_ok IS DISTINCT FROM true THEN RAISE EXCEPTION 'mux_capacity_not_equivalent'; END IF;

  FOREACH v_name IN ARRAY ARRAY[
    'sniper.mux_capacity_snapshot()','sniper.mux_dex_candidates(bigint[])',
    'sniper.mux_boost_candidates(bigint[])','sniper.mux_pump_candidates(bigint[])'
  ] LOOP
    IF pg_catalog.has_function_privilege('anon',v_name,'EXECUTE')
      OR pg_catalog.has_function_privilege('authenticated',v_name,'EXECUTE')
      OR pg_catalog.has_function_privilege('service_role',v_name,'EXECUTE') THEN
      RAISE EXCEPTION 'mux_internal_lane_exposed: %',v_name;
    END IF;
  END LOOP;

  -- Force all three paths to compile and demonstrate that an empty snapshot
  -- cannot publish any candidate. Public standalone wrappers are kept callable.
  IF EXISTS (SELECT 1 FROM sniper.mux_dex_candidates(ARRAY[]::bigint[]))
     OR EXISTS (SELECT 1 FROM sniper.mux_boost_candidates(ARRAY[]::bigint[]))
     OR EXISTS (SELECT 1 FROM sniper.mux_pump_candidates(ARRAY[]::bigint[])) THEN
    RAISE EXCEPTION 'mux_empty_capacity_returned_candidates';
  END IF;
  PERFORM count(*) FROM public.sniper_live_entry_candidates_mux_v2();
END;
$smoke$;
NOTIFY pgrst, 'reload schema';
COMMIT;
