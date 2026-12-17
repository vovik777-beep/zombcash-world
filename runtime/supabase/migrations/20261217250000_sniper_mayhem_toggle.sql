ALTER TABLE sniper.user_settings
  ADD COLUMN IF NOT EXISTS exclude_mayhem boolean NOT NULL DEFAULT true;
ALTER TABLE sniper.user_settings ALTER COLUMN exclude_mayhem SET DEFAULT true;
UPDATE sniper.user_settings SET exclude_mayhem=true WHERE exclude_mayhem IS DISTINCT FROM true;

CREATE OR REPLACE FUNCTION public.sniper_user_settings_set_exclude_mayhem(
  p_telegram_id bigint,
  p_exclude_mayhem boolean
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $function$
DECLARE v_value boolean;
BEGIN
  IF p_telegram_id IS NULL OR p_telegram_id <= 0 OR p_exclude_mayhem IS NULL THEN
    RAISE EXCEPTION 'invalid_sniper_mayhem_setting';
  END IF;
  UPDATE sniper.user_settings
     SET exclude_mayhem=p_exclude_mayhem, updated_at=pg_catalog.now()
   WHERE telegram_id=p_telegram_id
   RETURNING exclude_mayhem INTO v_value;
  IF NOT FOUND THEN
    INSERT INTO sniper.user_settings(telegram_id,exclude_mayhem)
    VALUES(p_telegram_id,p_exclude_mayhem)
    ON CONFLICT (telegram_id) DO UPDATE
      SET exclude_mayhem=EXCLUDED.exclude_mayhem,updated_at=pg_catalog.now()
    RETURNING exclude_mayhem INTO v_value;
  END IF;
  RETURN pg_catalog.jsonb_build_object('excludeMayhem',v_value);
END;
$function$;
REVOKE ALL ON FUNCTION public.sniper_user_settings_set_exclude_mayhem(bigint,boolean) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_user_settings_set_exclude_mayhem(bigint,boolean) TO service_role;

CREATE OR REPLACE FUNCTION public.sniper_user_settings_get(p_telegram_id bigint)
RETURNS jsonb LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO ''
AS $function$
  SELECT COALESCE(
    (SELECT pg_catalog.jsonb_build_object(
      'enabled',s.enabled,'mode',s.mode,'live_armed',s.live_armed,
      'paper_capital_sol',s.paper_capital_sol,'min_buy_count',s.min_buy_count,
      'min_price_move_pct',s.min_price_move_pct,'stop_loss_pct',s.stop_loss_pct,
      'idle_exit_seconds',s.idle_exit_seconds,'paper_fee_bps',s.paper_fee_bps,
      'paper_network_fee_sol',s.paper_network_fee_sol,'take_profit_pct',s.take_profit_pct,
      'max_trade_sol',s.max_trade_sol,'max_open_positions',s.max_open_positions,
      'max_daily_loss_sol',s.max_daily_loss_sol,'max_slippage_bps',s.max_slippage_bps,
      'buy_window_seconds',s.buy_window_seconds,'require_socials',s.require_socials,
      'exclude_mayhem',s.exclude_mayhem)
     FROM sniper.user_settings s WHERE s.telegram_id=p_telegram_id LIMIT 1),
    pg_catalog.jsonb_build_object(
      'enabled',false,'mode','paper','live_armed',false,'paper_capital_sol',10,
      'min_buy_count',3,'min_price_move_pct',0.2,'stop_loss_pct',5,
      'idle_exit_seconds',60,'paper_fee_bps',100,'paper_network_fee_sol',0.00005,
      'take_profit_pct',10,'max_trade_sol',0.05,'max_open_positions',1,
      'max_daily_loss_sol',0.10,'max_slippage_bps',300,'buy_window_seconds',60,
      'require_socials',false,'exclude_mayhem',true)
  );
$function$;

CREATE OR REPLACE FUNCTION public.sniper_live_entry_candidates()
RETURNS TABLE(telegram_id bigint,mint text,launch_at timestamptz,entry_at timestamptz,
  entry_price_sol numeric,entry_trader text,max_trade_sol numeric,max_slippage_bps integer)
LANGUAGE sql SECURITY DEFINER SET search_path TO ''
AS $function$
 SELECT s.telegram_id,l.mint,first_buy.first_buy_at,first_buy.first_buy_at,
        first_buy.first_buy_price,first_buy.first_buy_trader,s.max_trade_sol,s.max_slippage_bps
 FROM sniper.user_settings s
 JOIN sniper.wallets w ON w.telegram_id=s.telegram_id AND w.status='active'
   AND w.custody_mode='managed' AND w.vault_secret_id IS NOT NULL
 JOIN sniper.launches l ON l.received_at>=pg_catalog.now()-interval '24 hours'
   AND l.event_at<=pg_catalog.now()+interval '5 seconds'
   AND (s.exclude_mayhem IS NOT TRUE OR l.is_mayhem IS FALSE)
 CROSS JOIN LATERAL (
   SELECT t.event_at first_buy_at,t.received_at first_buy_received_at,
          t.price_sol first_buy_price,t.trader first_buy_trader,t.sol_amount first_buy_sol
   FROM sniper.token_trades t
   WHERE t.mint=l.mint AND t.side='buy' AND t.price_sol>0 AND t.sol_amount>=0.001
     AND t.source IN ('pumpportal','helius_standard_ws')
     AND (l.creator IS NULL OR t.trader IS DISTINCT FROM l.creator)
   ORDER BY t.event_at ASC,t.id ASC LIMIT 1
 ) first_buy
 WHERE s.mode='live' AND s.enabled=true AND s.live_armed=true AND s.live_confirmed_at IS NOT NULL
   AND first_buy.first_buy_at>=pg_catalog.now()-interval '15 seconds'
   AND first_buy.first_buy_received_at>=pg_catalog.now()-interval '15 seconds'
   AND first_buy.first_buy_received_at<=pg_catalog.now()+interval '5 seconds'
   AND first_buy.first_buy_at<=pg_catalog.now()+interval '5 seconds'
   AND first_buy.first_buy_received_at-first_buy.first_buy_at<=interval '5 seconds'
   AND first_buy.first_buy_sol>=0.001
   AND (greatest(1,coalesce(s.min_buy_count,1))=1 OR (
     SELECT count(DISTINCT t.trader) FROM sniper.token_trades t
     WHERE t.mint=l.mint AND t.side='buy' AND t.price_sol>0
       AND t.sol_amount>=0.001 AND t.trader IS NOT NULL
       AND t.source IN ('pumpportal','helius_standard_ws')
       AND (l.creator IS NULL OR t.trader IS DISTINCT FROM l.creator)
       AND t.event_at>=first_buy.first_buy_at
       AND t.event_at<=pg_catalog.now()+interval '5 seconds'
       AND t.event_at<=first_buy.first_buy_at+pg_catalog.make_interval(secs=>greatest(1,coalesce(s.buy_window_seconds,15)))
       AND t.received_at>=pg_catalog.now()-interval '15 seconds'
       AND t.received_at<=pg_catalog.now()+interval '5 seconds'
       AND t.received_at-t.event_at<=interval '5 seconds'
   )>=greatest(1,coalesce(s.min_buy_count,1)))
   AND (l.creator IS NULL OR first_buy.first_buy_trader IS DISTINCT FROM l.creator)
   AND (NOT s.require_socials OR EXISTS(SELECT 1 FROM sniper.token_social_status ss WHERE ss.mint=l.mint AND ss.has_socials IS TRUE))
   AND NOT EXISTS(SELECT 1 FROM sniper.positions p WHERE p.telegram_id=s.telegram_id AND p.mint=l.mint)
   AND NOT EXISTS(SELECT 1 FROM sniper.live_orders o WHERE o.telegram_id=s.telegram_id AND o.mint=l.mint AND o.side='buy')
   AND ((SELECT count(*) FROM sniper.positions p WHERE p.telegram_id=s.telegram_id AND p.status IN ('buy_pending','open','sell_pending'))
     +(SELECT count(*) FROM sniper.live_orders o WHERE o.telegram_id=s.telegram_id AND o.side='buy'
       AND (o.status IN ('prepared','broadcasting','submitted','unknown')
         OR (o.status='confirmed' AND NOT EXISTS(SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id=o.id))))
     )<s.max_open_positions
   AND NOT (s.creator_policy='first' AND l.creator IS NOT NULL
     AND (SELECT count(*) FROM sniper.launches history WHERE history.creator=l.creator)>1)
   AND NOT (s.creator_policy='repeat' AND (l.creator IS NULL
     OR (SELECT count(*) FROM sniper.launches history WHERE history.creator=l.creator)<=1))
 ORDER BY first_buy.first_buy_at ASC LIMIT 100;
$function$;


-- Keep the per-user Paper engine aligned with the same preference. Existing
-- positions are still monitored and exited; this guard only blocks new entries.
DO $migration$
DECLARE
  v_definition text;
BEGIN
  v_definition := pg_catalog.pg_get_functiondef('public.sniper_paper_engine_process(text)'::regprocedure);
  v_definition := pg_catalog.replace(v_definition,
    'select l.event_at,l.token_name,l.token_symbol,l.creator,l.source into v_launch',
    'select l.event_at,l.token_name,l.token_symbol,l.creator,l.source,l.is_mayhem into v_launch');
  v_definition := pg_catalog.replace(v_definition,
    'null::text as creator,''paper_position_price_refresh''::text as source',
    'null::text as creator,''paper_position_price_refresh''::text as source,false as is_mayhem');
  v_definition := pg_catalog.replace(v_definition,
    'if not v_user.enabled then continue; end if;',
    'if not v_user.enabled then continue; end if;' || chr(10) ||
    '    if v_user.exclude_mayhem and v_launch.is_mayhem IS DISTINCT FROM false then continue; end if;');
  IF v_definition NOT LIKE '%v_user.exclude_mayhem%' OR v_definition NOT LIKE '%l.is_mayhem into v_launch%' THEN
    RAISE EXCEPTION 'could_not_patch_sniper_paper_mayhem_guard';
  END IF;
  EXECUTE v_definition;
END;
$migration$;
