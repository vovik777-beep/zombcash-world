-- Shared transaction-scoped lock for SELL confirmation, fill application and
-- external-zero close. The key is stable per (telegram_id, wallet_id, mint).
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '20s';
DO $migration$
DECLARE d text; n text;
BEGIN
 d := pg_catalog.pg_get_functiondef('public.sniper_live_order_transition(uuid,text,text,text,bigint)'::pg_catalog.regprocedure);
 n := pg_catalog.replace(d, 'declare
  v_order sniper.live_orders%rowtype;
begin', 'declare
  v_order sniper.live_orders%rowtype;
  v_lock_telegram_id bigint;
  v_lock_wallet_id uuid;
  v_lock_mint text;
  v_lock_side text;
begin');
 IF n=d THEN RAISE EXCEPTION 'transition declaration anchor missing'; END IF; d:=n;
 n:=pg_catalog.replace(d, '  select * into v_order
    from sniper.live_orders
   where id = p_order_id
   for update;', '  if p_status = ''confirmed'' then
    select telegram_id, wallet_id, mint, side into v_lock_telegram_id, v_lock_wallet_id, v_lock_mint, v_lock_side
      from sniper.live_orders where id = p_order_id;
    if found and v_lock_side = ''sell'' then
      perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(v_lock_telegram_id::text || '':'' || v_lock_wallet_id::text || '':'' || v_lock_mint, 0));
    end if;
  end if;
  select * into v_order from sniper.live_orders where id = p_order_id for update;');
 IF n=d THEN RAISE EXCEPTION 'transition lock anchor missing'; END IF; d:=n;
 n:=pg_catalog.replace(d, '  if not found then raise exception ''live_order_not_found''; end if;', '  if not found then raise exception ''live_order_not_found''; end if;
  if p_status = ''confirmed'' and v_order.side = ''sell'' and
    (v_order.telegram_id is distinct from v_lock_telegram_id or v_order.wallet_id is distinct from v_lock_wallet_id or v_order.mint is distinct from v_lock_mint) then
    raise exception ''live_order_identity_changed_during_reconciliation'';
  end if;');
 IF n=d THEN RAISE EXCEPTION 'transition identity anchor missing'; END IF; EXECUTE n;

 d:=pg_catalog.pg_get_functiondef('public.sniper_live_position_apply_fill(uuid,numeric,numeric,numeric,bigint,timestamp with time zone)'::pg_catalog.regprocedure);
 n:=pg_catalog.replace(d, '  v_result_status text;
BEGIN', '  v_result_status text;
  v_lock_telegram_id bigint;
  v_lock_wallet_id uuid;
  v_lock_mint text;
  v_lock_side text;
BEGIN');
 IF n=d THEN RAISE EXCEPTION 'fill declaration anchor missing'; END IF; d:=n;
 n:=pg_catalog.replace(d, '  SELECT * INTO v_order FROM sniper.live_orders WHERE id = p_order_id FOR UPDATE;', '  SELECT telegram_id, wallet_id, mint, side INTO v_lock_telegram_id, v_lock_wallet_id, v_lock_mint, v_lock_side
    FROM sniper.live_orders WHERE id = p_order_id;
  IF FOUND AND v_lock_side = ''sell'' THEN
    PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(v_lock_telegram_id::text || '':'' || v_lock_wallet_id::text || '':'' || v_lock_mint, 0));
  END IF;
  SELECT * INTO v_order FROM sniper.live_orders WHERE id = p_order_id FOR UPDATE;
  IF FOUND AND v_order.side = ''sell'' AND
    (v_order.telegram_id IS DISTINCT FROM v_lock_telegram_id OR v_order.wallet_id IS DISTINCT FROM v_lock_wallet_id OR v_order.mint IS DISTINCT FROM v_lock_mint) THEN
    RAISE EXCEPTION ''live_order_identity_changed_during_reconciliation'';
  END IF;');
 IF n=d THEN RAISE EXCEPTION 'fill lock anchor missing'; END IF; EXECUTE n;

 d:=pg_catalog.pg_get_functiondef('public.sniper_live_position_close_external_zero_balance(uuid,uuid,numeric,numeric,integer,boolean)'::pg_catalog.regprocedure);
 n:=pg_catalog.replace(d, '  v_net_pct numeric;
BEGIN', '  v_net_pct numeric;
  v_lock_telegram_id bigint;
  v_lock_wallet_id uuid;
  v_lock_mint text;
BEGIN');
 IF n=d THEN RAISE EXCEPTION 'close declaration anchor missing'; END IF; d:=n;
 n:=pg_catalog.replace(d, '  SELECT * INTO v_order
  FROM sniper.live_orders
  WHERE id = p_order_id
  FOR UPDATE;', '  SELECT telegram_id, wallet_id, mint INTO v_lock_telegram_id, v_lock_wallet_id, v_lock_mint
    FROM sniper.positions WHERE id = p_position_id;
  IF NOT FOUND THEN RAISE EXCEPTION ''external_zero_balance_position_identity_missing''; END IF;
  PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(v_lock_telegram_id::text || '':'' || v_lock_wallet_id::text || '':'' || v_lock_mint, 0));
  SELECT * INTO v_order FROM sniper.live_orders WHERE id = p_order_id FOR UPDATE;');
 IF n=d THEN RAISE EXCEPTION 'close lock anchor missing'; END IF; d:=n;
 n:=pg_catalog.replace(d, '  IF NOT FOUND THEN RAISE EXCEPTION ''external_zero_balance_position_not_found''; END IF;', '  IF NOT FOUND THEN RAISE EXCEPTION ''external_zero_balance_position_not_found''; END IF;
  IF v_position.telegram_id IS DISTINCT FROM v_lock_telegram_id OR v_position.wallet_id IS DISTINCT FROM v_lock_wallet_id OR v_position.mint IS DISTINCT FROM v_lock_mint THEN
    RAISE EXCEPTION ''live_position_identity_changed_during_reconciliation'';
  END IF;');
 IF n=d THEN RAISE EXCEPTION 'close identity anchor missing'; END IF; EXECUTE n;
END;
$migration$;
NOTIFY pgrst, 'reload schema';
