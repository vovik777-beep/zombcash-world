-- Behavioral tests in the isolated fixture only (run after migration).
BEGIN;
DO $regression$
DECLARE
  ts timestamptz:=pg_catalog.now();
  action_value text; why text;
  r record;
BEGIN
  -- High growth from an old provider message cannot impose a 30-minute ban.
  SELECT action,reason INTO action_value,why FROM public.sniper_live_vertical_reversal_guard('old-provider',
    jsonb_build_object('signal',jsonb_build_object('observed_at',ts-interval '2 minutes','metrics',jsonb_build_object('price_change_1h_pct',400))));
  IF action_value IS DISTINCT FROM 'allow' THEN RAISE EXCEPTION 'stale_provider_no_timer: %, %',action_value,why; END IF;

  -- External 5m/1h metrics remain completely non-blocking, even when fresh.
  SELECT action INTO action_value FROM public.sniper_live_vertical_reversal_guard('fresh-provider',
    jsonb_build_object('signal',jsonb_build_object('observed_at',ts,'metrics',jsonb_build_object('price_change_1h_pct',400))));
  IF action_value IS DISTINCT FROM 'allow' THEN RAISE EXCEPTION 'external_metric_must_not_gate'; END IF;
  -- A genuinely old on-chain first BUY is risk context, not a lifetime ban.
  INSERT INTO sniper.first_launch_buys VALUES ('old-first',ts-interval '61 seconds',0.2,'first-sig','A','creator');
  INSERT INTO sniper.token_trades(mint,side,price_sol,sol_amount,token_amount,signature,trader,event_at,received_at)
    SELECT 'old-first','buy',price,0.005,1,'stable'||i,CASE WHEN i%2=0 THEN 'A' ELSE 'B' END,
      ts-(5-i)*interval '1 second',ts-(5-i)*interval '1 second'
    FROM unnest(ARRAY[1,1.01,1.02,1.03,1.04,1.05]::numeric[]) WITH ORDINALITY x(price,i)
    WHERE i<=5;
  SELECT action,reason INTO action_value,why FROM public.sniper_live_vertical_reversal_guard('old-first','{}'::jsonb);
  IF action_value IS DISTINCT FROM 'allow' OR why IS DISTINCT FROM 'fresh_base_and_independent_demand_confirmed' THEN
    RAISE EXCEPTION 'fresh_base_should_pass: %, %',action_value,why; END IF;

  -- Empty JSON (the existing all-BUY trigger's call form) must still reject
  -- a rapid local 4x rise. No reliance on a source message or candidate field.
  INSERT INTO sniper.token_trades(mint,side,price_sol,sol_amount,token_amount,signature,trader,event_at,received_at)
    SELECT 'rapid','buy',price,0.005,1,'rapid'||i,CASE WHEN i%2=0 THEN 'A' ELSE 'B' END,
      ts-(4-i)*interval '1 second',ts-(4-i)*interval '1 second'
    FROM unnest(ARRAY[1,2,4,4.1]::numeric[]) WITH ORDINALITY x(price,i);
  SELECT action INTO action_value FROM public.sniper_live_vertical_reversal_guard('rapid','{}'::jsonb);
  IF action_value IS DISTINCT FROM 'defer_buy' THEN RAISE EXCEPTION 'empty_json_must_not_bypass'; END IF;

  -- True pullback and independent buyers establish a new base in 3 seconds.
  INSERT INTO sniper.token_trades(mint,side,price_sol,sol_amount,token_amount,signature,trader,event_at,received_at)
    SELECT 'recover',CASE WHEN i IN (3,4) THEN 'sell' ELSE 'buy' END,price,0.005,1,'recover'||i,
      CASE WHEN i%2=0 THEN 'A' ELSE 'B' END,ts-(7-i)*interval '1 second',ts-(7-i)*interval '1 second'
    FROM unnest(ARRAY[1,4,3.5,3,3.05,3.1,3.2]::numeric[]) WITH ORDINALITY x(price,i);
  SELECT action,reason INTO action_value,why FROM public.sniper_live_vertical_reversal_guard('recover','{}'::jsonb);
  IF action_value IS DISTINCT FROM 'allow' OR why IS DISTINCT FROM 'fresh_base_and_independent_demand_confirmed' THEN
    RAISE EXCEPTION 'confirmed_recovery_should_pass: %, %',action_value,why; END IF;
  UPDATE sniper.token_trades SET trader='one-wallet' WHERE mint='recover' AND side='buy';
  SELECT action INTO action_value FROM public.sniper_live_vertical_reversal_guard('recover','{}'::jsonb);
  IF action_value IS DISTINCT FROM 'defer_buy' THEN RAISE EXCEPTION 'one_wallet_must_not_reenter'; END IF;

  -- A confirmed exit on a 2x+ entry must not liquidate a different position
  -- that bought the same token much later near the peak.
  INSERT INTO sniper.positions(id,mint,status,quantity,opened_at,entry_price) VALUES
    ('00000000-0000-0000-0000-000000000001','reversal','open',1,ts-interval '7 seconds',1),
    ('00000000-0000-0000-0000-000000000002','reversal','open',1,ts-interval '3 seconds',4);
  INSERT INTO sniper.token_trades(mint,side,price_sol,sol_amount,token_amount,signature,trader,event_at,received_at)
    SELECT 'reversal',CASE WHEN i<=3 THEN 'buy' ELSE 'sell' END,price,0.005,1,'reversal'||i,'A',
      ts-(6-i)*interval '1 second',ts-(6-i)*interval '1 second'
    FROM unnest(ARRAY[1,2,4,3.8,3.7,3.5]::numeric[]) WITH ORDINALITY x(price,i);
  IF (SELECT count(*) FROM public.sniper_live_flash_dump_mints(true))<>1 THEN RAISE EXCEPTION 'position_scope_invalid'; END IF;
  SELECT * INTO r FROM public.sniper_live_flash_dump_mints(true);
  IF r.reason IS DISTINCT FROM 'vertical_reversal' OR r.position_id IS DISTINCT FROM '00000000-0000-0000-0000-000000000001'::uuid THEN
    RAISE EXCEPTION 'position_reversal_wrong: %',r; END IF;
  IF has_function_privilege('anon','public.sniper_live_flash_dump_mints(boolean)','EXECUTE')
    OR NOT has_function_privilege('service_role','public.sniper_live_flash_dump_mints(boolean)','EXECUTE') THEN
    RAISE EXCEPTION 'risk_rpc_permission_invalid'; END IF;
END;
$regression$;
ROLLBACK;
