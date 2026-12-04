-- Add token names/symbols to Live dashboard payload from the launch registry.
DO $migration$
DECLARE
  v_definition text;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_live_dashboard_snapshot(bigint)'::regprocedure
  ) INTO v_definition;

  IF pg_catalog.strpos(v_definition, '''name'',coalesce(l.token_name') > 0 THEN
    RETURN;
  END IF;

  v_definition := pg_catalog.replace(
    v_definition,
    '''symbol'',p.token_symbol,''status'',p.status,',
    '''symbol'',coalesce(p.token_symbol,l.token_symbol),''name'',coalesce(l.token_name,l.token_symbol),''status'',p.status,'
  );

  v_definition := pg_catalog.replace(
    v_definition,
    'from sniper.positions p join wallet w on w.id=p.wallet_id' || E'\n' ||
    ' where p.telegram_id=p_telegram_id)',
    'from sniper.positions p join wallet w on w.id=p.wallet_id' || E'\n' ||
    ' left join lateral (' ||
    'select l.token_name,l.token_symbol from sniper.launches l ' ||
    'where l.mint=p.mint order by l.event_at desc nulls last limit 1' ||
    ') l on true' || E'\n' ||
    ' where p.telegram_id=p_telegram_id)'
  );

  IF pg_catalog.strpos(v_definition, '''name'',coalesce(l.token_name') = 0
     OR pg_catalog.strpos(v_definition, 'left join lateral (select l.token_name') = 0 THEN
    RAISE EXCEPTION 'Live dashboard token metadata patch did not apply';
  END IF;

  EXECUTE v_definition;
END;
$migration$;
