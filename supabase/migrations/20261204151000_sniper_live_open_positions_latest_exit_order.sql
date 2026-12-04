-- Return the latest SELL order for each open position to exit workers.
-- A stale failed last_exit_order_id must not hide a newer unresolved SELL.
DO $migration$
DECLARE
  v_definition text;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_live_open_positions()'::regprocedure
  ) INTO v_definition;

  IF pg_catalog.strpos(v_definition, 'order by o.created_at desc limit 1') > 0 THEN
    RETURN;
  END IF;

  v_definition := pg_catalog.replace(
    v_definition,
    'p.last_exit_order_id,',
    '(select o.id from sniper.live_orders o ' ||
    'where o.telegram_id=p.telegram_id and o.wallet_id=p.wallet_id ' ||
    'and o.mint=p.mint and o.side=''sell'' ' ||
    'order by o.created_at desc limit 1),'
  );

  IF pg_catalog.strpos(v_definition, 'order by o.created_at desc limit 1') = 0 THEN
    RAISE EXCEPTION 'Latest Live exit order lookup patch did not apply';
  END IF;

  EXECUTE v_definition;
END;
$migration$;
