-- Increase only the existing ZombieCash operator's Live Sniper capacity
-- from six to seven concurrent positions. Resolve the account through the
-- same archived order used by the earlier account-scoped capacity migrations.
-- Fail closed if the owner or expected current value cannot be proven.
BEGIN;

DO $$
DECLARE
  v_order_id CONSTANT uuid := '57103987-9c6f-4d0a-a719-832df58b8e64';
  v_telegram_id bigint;
  v_current_limit integer;
BEGIN
  IF pg_catalog.to_regclass('sniper.live_orders_archive') IS NULL THEN
    RAISE EXCEPTION 'sniper_live_orders_archive_missing';
  END IF;

  SELECT telegram_id
    INTO v_telegram_id
    FROM sniper.live_orders_archive
   WHERE id = v_order_id
   LIMIT 1;

  IF v_telegram_id IS NULL THEN
    SELECT telegram_id
      INTO v_telegram_id
      FROM sniper.live_orders
     WHERE id = v_order_id
     LIMIT 1;
  END IF;

  IF v_telegram_id IS NULL THEN
    RAISE EXCEPTION 'could_not_resolve_sniper_owner_for_seven_position_cap';
  END IF;

  SELECT max_open_positions
    INTO v_current_limit
    FROM sniper.user_settings
   WHERE telegram_id = v_telegram_id
   FOR UPDATE;

  IF v_current_limit = 7 THEN
    RETURN;
  END IF;

  IF v_current_limit IS DISTINCT FROM 6 THEN
    RAISE EXCEPTION 'unexpected_sniper_position_cap; expected=6_or_7 actual=%',
      v_current_limit;
  END IF;

  UPDATE sniper.user_settings
     SET max_open_positions = 7,
         updated_at = pg_catalog.now()
   WHERE telegram_id = v_telegram_id
     AND max_open_positions = 6;

  IF NOT FOUND THEN
    RAISE EXCEPTION 'sniper_seven_position_cap_update_failed';
  END IF;
END $$;

COMMIT;
