DO $$
DECLARE guarded jsonb := '{"strategy":"pre_launch_entry","entry_risk_budget":{"lane":"prelaunch","max_parallel":2,"basis":"route"}}'; out jsonb; blocked boolean := false;
BEGIN
  INSERT INTO sniper.live_orders(id,telegram_id,mint,side,status) VALUES
    ('00000000-0000-0000-0000-000000000001',1,'a','buy','prepared'),
    ('00000000-0000-0000-0000-000000000002',1,'b','buy','prepared'),
    ('00000000-0000-0000-0000-000000000003',1,'c','buy','prepared'),
    ('00000000-0000-0000-0000-000000000004',2,'c','buy','prepared'),
    ('00000000-0000-0000-0000-000000000005',1,'d','buy','prepared');
  INSERT INTO sniper.launches VALUES ('a','creator');
  IF NOT public.sniper_live_order_set_source_attribution('00000000-0000-0000-0000-000000000001',guarded) THEN RAISE EXCEPTION 'first order blocked'; END IF;
  SELECT source_attribution INTO out FROM sniper.live_orders WHERE id='00000000-0000-0000-0000-000000000001';
  IF out #>> '{entry_market_snapshot,flow_5s,independent_buyers}' IS DISTINCT FROM '2' THEN RAISE EXCEPTION 'snapshot missing'; END IF;
  INSERT INTO sniper.positions VALUES ('a',1,'open','{"strategy":"pre_launch_entry"}','pre_launch_entry');
  IF NOT public.sniper_live_order_set_source_attribution('00000000-0000-0000-0000-000000000002',guarded) THEN RAISE EXCEPTION 'duplicate mint counted twice'; END IF;
  BEGIN
    PERFORM public.sniper_live_order_set_source_attribution('00000000-0000-0000-0000-000000000003',guarded);
  EXCEPTION WHEN raise_exception THEN
    IF SQLERRM <> 'live_profitability_lane_capacity' THEN RAISE; END IF;
    blocked := true;
  END;
  IF NOT blocked THEN RAISE EXCEPTION 'third order allowed'; END IF;
  out := public.sniper_live_order_set_source_attribution_v2('00000000-0000-0000-0000-000000000003',guarded);
  IF out->>'errorCode' IS DISTINCT FROM 'live_profitability_lane_capacity' OR out->>'accepted' IS DISTINCT FROM 'false' THEN
    RAISE EXCEPTION 'guard rejection not classified: %',out;
  END IF;
  IF NOT public.sniper_live_order_set_source_attribution('00000000-0000-0000-0000-000000000004',guarded) THEN RAISE EXCEPTION 'wrong account limited'; END IF;
  IF NOT public.sniper_live_order_set_source_attribution('00000000-0000-0000-0000-000000000005','{"strategy":"dex"}') THEN RAISE EXCEPTION 'unrelated DEX order blocked'; END IF;
  UPDATE sniper.live_orders SET status='failed' WHERE id='00000000-0000-0000-0000-000000000002';
  out := public.sniper_live_order_set_source_attribution_v2('00000000-0000-0000-0000-000000000003',guarded);
  IF out->>'accepted' IS DISTINCT FROM 'true' THEN RAISE EXCEPTION 'slot did not reopen: %',out; END IF;
  IF public.sniper_live_order_set_source_attribution('00000000-0000-0000-0000-000000000002',guarded) THEN RAISE EXCEPTION 'terminal order changed'; END IF;
END $$;
INSERT INTO sniper.token_trades VALUES
 (1,'a','x','buy',1,1,1,'sig1',clock_timestamp()-interval '2 seconds',clock_timestamp()-interval '2 seconds'),
 (2,'a','x','sell',2,0.9,1,'sig2',clock_timestamp()-interval '1 seconds',clock_timestamp()-interval '1 seconds'),
 (3,'a','z','sell',9,0.1,1,NULL,clock_timestamp(),clock_timestamp()),
 (4,'a','z','sell',9,0.1,1,'future',clock_timestamp()+interval '2 seconds',clock_timestamp()),
 (5,'a','z','sell',9,0.1,1,'old',clock_timestamp()-interval '60 seconds',clock_timestamp());
DO $$
DECLARE r record;
BEGIN
 SELECT * INTO r FROM public.sniper_live_exit_momentum(ARRAY['a']);
 IF r.buy_count<>1 OR r.sell_count<>1 OR r.last_price_sol<>0.9 THEN RAISE EXCEPTION 'invalid trade admitted: %',r; END IF;
END $$;
