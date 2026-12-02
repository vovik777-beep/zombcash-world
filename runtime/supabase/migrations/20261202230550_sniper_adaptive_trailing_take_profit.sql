-- Adaptive trailing take-profit shared by Paper and Live Sniper.
-- take_profit_pct is the net-profit activation threshold; no partial exits are used.

ALTER TABLE sniper.paper_positions
  ADD COLUMN IF NOT EXISTS peak_net_pnl_pct numeric NOT NULL DEFAULT 0;
ALTER TABLE sniper.positions
  ADD COLUMN IF NOT EXISTS peak_net_pnl_pct numeric NOT NULL DEFAULT 0;

UPDATE sniper.paper_positions
   SET peak_net_pnl_pct = greatest(0,coalesce(net_pnl_pct,0))
 WHERE status='open';
UPDATE sniper.positions
   SET peak_net_pnl_pct = greatest(0,coalesce(net_pnl_pct,0))
 WHERE status='open';

ALTER TABLE sniper.paper_positions
  DROP CONSTRAINT IF EXISTS paper_positions_exit_reason_check;
ALTER TABLE sniper.paper_positions
  ADD CONSTRAINT paper_positions_exit_reason_check
  CHECK (exit_reason IS NULL OR exit_reason = ANY (ARRAY['target'::text,'stop'::text,'manual'::text,'stagnant'::text,'trailing_stop'::text]));

CREATE OR REPLACE FUNCTION public.sniper_adaptive_trailing_distance(p_peak_net_pct numeric)
RETURNS numeric
LANGUAGE sql
IMMUTABLE
STRICT
SET search_path TO ''
AS $function$
  SELECT CASE
    WHEN p_peak_net_pct >= 100 THEN 4::numeric
    WHEN p_peak_net_pct >= 60 THEN 6::numeric
    WHEN p_peak_net_pct >= 12 THEN 8::numeric
    ELSE NULL::numeric
  END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_adaptive_trailing_distance(numeric) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_adaptive_trailing_distance(numeric) TO service_role;

CREATE OR REPLACE FUNCTION public.sniper_paper_engine_process(p_mint text)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
declare
  v_launch record; v_stats record; v_entry record; v_price numeric; v_mark_price numeric;
  v_position_price numeric; v_mark_source text;
  v_price_at timestamptz; v_mark_price_at timestamptz; v_latest_side text;
  v_fee_fraction numeric; v_net numeric; v_pct numeric; v_peak numeric; v_trail_distance numeric; v_daily_loss numeric;
  v_open_count integer; v_available numeric; v_buy numeric; v_quantity numeric;
  v_reason text; v_entered integer := 0; v_updated integer := 0; v_closed integer := 0;
  v_window_start timestamptz; v_now timestamptz := pg_catalog.now(); v_user record; v_position record;
begin
  if p_mint is null or pg_catalog.length(p_mint) < 32 or pg_catalog.length(p_mint) > 44
     or p_mint !~ '^[1-9A-HJ-NP-Za-km-z]+$' then raise exception 'invalid_sniper_paper_mint'; end if;

  select l.event_at,l.token_name,l.token_symbol,l.creator,l.source into v_launch
    from sniper.launches l where l.mint=p_mint;
  if not found then
    select p.opened_at as event_at,p.token_name,p.token_symbol,
           null::text as creator,'paper_position_price_refresh'::text as source
      into v_launch
      from sniper.paper_positions p
     where p.mint=p_mint and p.status='open'
     order by p.opened_at asc limit 1;
    if not found then
      return pg_catalog.jsonb_build_object('ok',false,'reason','launch_not_found');
    end if;
  end if;

  select coalesce(min(t.received_at),v_launch.event_at) into v_window_start
    from sniper.token_trades t
   where t.mint=p_mint and t.received_at>=v_launch.event_at;

  select count(*)::integer as trade_count,
    count(*) filter(where t.side='buy')::integer as buy_count,
    count(*) filter(where t.side='sell')::integer as sell_count,
    count(distinct t.trader) filter(where t.side='buy')::integer as unique_buyers,
    coalesce(sum(t.sol_amount) filter(where t.side='buy'),0) as buy_sol,
    coalesce(sum(t.sol_amount) filter(where t.side='sell'),0) as sell_sol,
    (array_agg(t.price_sol order by t.event_at asc,t.received_at asc) filter(where t.price_sol is not null))[1] as first_price,
    (array_agg(t.price_sol order by t.event_at desc,t.received_at desc) filter(where t.price_sol is not null))[1] as last_price
  into v_stats from sniper.token_trades t
   where t.mint=p_mint and t.received_at>=v_window_start
     and t.received_at<v_window_start+interval '120 seconds';

  select t.price_sol,t.event_at into v_price,v_price_at from sniper.token_trades t
   where t.mint=p_mint and t.price_sol>0 order by t.event_at desc limit 1;

  select t.side into v_latest_side
    from sniper.token_trades t
   where t.mint=p_mint
     and t.received_at>=v_window_start
     and t.received_at<=v_window_start+interval '120 seconds'
   order by t.received_at desc,t.event_at desc limit 1;

  select m.price_sol,m.observed_at,m.source into v_mark_price,v_mark_price_at,v_mark_source
    from sniper.paper_price_marks m
   where m.mint=p_mint and m.source in ('dexscreener','jupiter','geckoterminal')
     and m.liquidity_usd>=500 and m.observed_at>=v_now-interval '90 seconds'
   order by m.observed_at desc limit 1;
  if v_price is not null and v_price_at>=v_now-interval '30 seconds' then
    v_mark_price:=v_price;
    v_mark_price_at:=v_price_at;
    v_mark_source:='trade';
  end if;

  for v_user in
    select s.* from sniper.user_settings s
     where s.mode='paper' and (s.enabled=true or exists(
       select 1 from sniper.paper_positions p where p.telegram_id=s.telegram_id and p.status='open'))
     order by s.telegram_id
  loop
    perform pg_catalog.pg_advisory_xact_lock(
      pg_catalog.hashtextextended(v_user.telegram_id::text || ':' || p_mint, 0)
    );

    select p.* into v_position from sniper.paper_positions p
     where p.telegram_id=v_user.telegram_id and p.mint=p_mint and p.status='open'
     order by p.created_at desc limit 1 for update;

    if found then
      if v_mark_price is null or v_mark_price<=0 or v_mark_price_at is null
         or v_mark_price_at < v_now-interval '90 seconds' then continue; end if;
      v_position_price:=v_mark_price*coalesce(v_position.price_scale,1);
      v_fee_fraction:=greatest(0,least(v_user.paper_fee_bps,5000))::numeric/20000;
      v_net:=(v_position.token_quantity*v_position_price*(1-v_fee_fraction))-v_user.paper_network_fee_sol-v_position.buy_amount_sol;
      v_pct:=case when v_position.buy_amount_sol>0 then v_net/v_position.buy_amount_sol*100 else 0 end;
      v_peak:=greatest(coalesce(v_position.peak_net_pnl_pct,0),v_pct);
      v_trail_distance:=public.sniper_adaptive_trailing_distance(v_peak);
      v_reason:=case when v_pct<=-v_user.stop_loss_pct then 'stop'
                     when v_peak>=v_user.take_profit_pct and v_trail_distance is not null
                       and v_pct<=v_peak-v_trail_distance then 'trailing_stop'
                     when v_peak<v_user.take_profit_pct and v_position.last_movement_at is not null
                       and not (v_position.last_price_sol>0
                         and abs((v_position_price/v_position.last_price_sol-1)*100)>=v_user.min_price_move_pct)
                       and v_now>=v_position.last_movement_at+pg_catalog.make_interval(secs=>v_user.idle_exit_seconds)
                       then 'stagnant'
                     else null end;
      update sniper.paper_positions set last_price_sol=v_position_price,net_pnl_sol=v_net,net_pnl_pct=v_pct,
        peak_net_pnl_pct=v_peak,
        status=case when v_reason is null then 'open' else 'closed' end,exit_reason=v_reason,
        closed_at=case when v_reason is null then null else v_now end,
        last_movement_at=case when v_position_price is not null and v_position.last_price_sol>0
          and abs((v_position_price/v_position.last_price_sol-1)*100)>=v_user.min_price_move_pct
          then v_now else v_position.last_movement_at end,
        updated_at=v_now where id=v_position.id;
      v_updated:=v_updated+1;
      if v_reason is not null then
        v_closed:=v_closed+1;
        insert into sniper.events(telegram_id,event_type,severity,event_code,details)
        values(v_user.telegram_id,'paper_sell','info',v_reason,
          pg_catalog.jsonb_build_object('mint',p_mint,'netPnlSol',v_net,'netPnlPct',v_pct,'priceSol',v_position_price,
            'priceScale',coalesce(v_position.price_scale,1),
            'stopLossTargetPct',v_user.stop_loss_pct,
            'peakNetPnlPct',v_peak,'trailingDistancePct',v_trail_distance,
            'trailingActivationPct',v_user.take_profit_pct,
            'stopLossOvershootPct',case when v_reason='stop' then greatest(0,abs(v_pct)-v_user.stop_loss_pct) else 0 end,
            'source',v_launch.source,
            'watchdogCheck',not (v_price_at is not null and v_price_at>=v_now-interval '30 seconds'),
            'priceSource',coalesce(v_mark_source,'unknown')));
      end if;
      continue;
    end if;

    if not v_user.enabled then continue; end if;
    if exists(select 1 from sniper.paper_positions p
      where p.telegram_id=v_user.telegram_id and p.mint=p_mint) then continue; end if;

    -- Entry quality: require four buys, three distinct buyers, net buy flow,
    -- buy-side count dominance, rising price, and a latest trade that is a buy.
    if coalesce(v_stats.buy_count,0)<greatest(1,v_user.min_buy_count)
       or coalesce(v_stats.unique_buyers,0)<3
       or coalesce(v_stats.buy_count,0)<=coalesce(v_stats.sell_count,0)
       or coalesce(v_stats.buy_sol,0)<=coalesce(v_stats.sell_sol,0)
       or v_stats.first_price is null or v_stats.first_price<=0
       or v_stats.last_price is null or v_stats.last_price<=v_stats.first_price
       or v_latest_side is distinct from 'buy' then
      continue;
    end if;

    if v_user.require_socials and not exists (
      select 1 from sniper.token_social_status ss
       where ss.mint=p_mint and ss.has_socials is true
    ) then continue; end if;

    if v_user.creator_policy='first' and v_launch.creator is not null
       and (select count(*) from sniper.launches history where history.creator=v_launch.creator)>1 then continue; end if;
    if v_user.creator_policy='repeat' and (v_launch.creator is null
       or (select count(*) from sniper.launches history where history.creator=v_launch.creator)<=1) then continue; end if;

    select t.price_sol,t.event_at,t.trader,t.side,t.received_at into v_entry
      from sniper.token_trades t
     where t.mint=p_mint
       and t.side='buy'
       and t.price_sol>0
       and t.received_at>=v_window_start
       and t.received_at<=v_window_start+interval '120 seconds'
       and t.received_at>=v_now-interval '30 seconds'
       and t.received_at<=v_now+interval '5 seconds'
     order by t.received_at desc,t.event_at desc
     limit 1;
    if v_entry.price_sol is null
       or v_now>v_window_start+interval '120 seconds'
       then continue; end if;

    select count(*)::integer into v_open_count from sniper.paper_positions p
     where p.telegram_id=v_user.telegram_id and p.status='open';
    if v_open_count>=v_user.max_open_positions then continue; end if;

    select coalesce(sum(p.net_pnl_sol) filter(where p.net_pnl_sol<0),0) into v_daily_loss
      from sniper.paper_positions p where p.telegram_id=v_user.telegram_id
       and p.status='closed' and p.closed_at>=date_trunc('day',v_now);
    if v_user.max_daily_loss_sol>0 and abs(least(0,coalesce(v_daily_loss,0)))>=v_user.max_daily_loss_sol then continue; end if;

    select v_user.paper_capital_sol+coalesce(sum(p.net_pnl_sol) filter(where p.status='closed'),0)
      -coalesce(sum(p.buy_amount_sol) filter(where p.status='open'),0) into v_available
      from sniper.paper_positions p where p.telegram_id=v_user.telegram_id;
    v_buy:=least(v_user.max_trade_sol,coalesce(v_available,0));
    if v_buy<=0 then continue; end if;

    v_fee_fraction:=greatest(0,least(v_user.paper_fee_bps,5000))::numeric/20000;
    v_quantity:=(v_buy-v_user.paper_network_fee_sol-(v_buy*v_fee_fraction))/v_entry.price_sol;
    if v_quantity<=0 then continue; end if;

    insert into sniper.paper_positions(id,telegram_id,mint,token_symbol,token_name,buy_amount_sol,
      entry_price_sol,last_price_sol,token_quantity,net_pnl_sol,net_pnl_pct,status,exit_reason,opened_at,updated_at)
    values(pg_catalog.gen_random_uuid(),v_user.telegram_id,p_mint,
      coalesce(nullif(v_launch.token_symbol,''),'TOKEN'),coalesce(v_launch.token_name,''),
      v_buy,v_entry.price_sol,v_entry.price_sol,v_quantity,0,0,'open',null,v_now,v_now);

    insert into sniper.events(telegram_id,event_type,severity,event_code,details)
    values(v_user.telegram_id,'paper_buy','info','confirmed_buy_momentum',
      pg_catalog.jsonb_build_object('mint',p_mint,'buySol',v_buy,'entryPriceSol',v_entry.price_sol,
        'entryTradeAt',v_entry.event_at,'entryTrader',v_entry.trader,
        'entryTradeSide',v_entry.side,'entryReceivedAt',v_entry.received_at,
        'entryPricingPolicy','latest_fresh_buy_after_momentum_confirmation',
        'tradeCount',v_stats.trade_count,'buyCount',v_stats.buy_count,'uniqueBuyers',v_stats.unique_buyers,
        'sellCount',v_stats.sell_count,'buySolWindow',v_stats.buy_sol,'sellSolWindow',v_stats.sell_sol,
        'priceChangePct',case when v_stats.first_price>0 then (v_stats.last_price/v_stats.first_price-1)*100 else null end,
        'strategy','confirmed_buy_momentum_4_buys_3_buyers_positive_net_flow_rising_price',
        'maxOpenPositions',v_user.max_open_positions,'maxDailyLossSol',v_user.max_daily_loss_sol,
        'source',v_launch.source));
    v_entered:=v_entered+1;
  end loop;
  return pg_catalog.jsonb_build_object('ok',true,'entered',v_entered,'updated',v_updated,'closed',v_closed);
end;
$function$;


DROP FUNCTION public.sniper_live_open_positions();
CREATE OR REPLACE FUNCTION public.sniper_live_open_positions()
 RETURNS TABLE(position_id uuid, telegram_id bigint, wallet_id uuid, mint text, quantity numeric, invested_sol numeric, initial_invested_sol numeric, realized_proceeds_sol numeric, entry_price numeric, last_mark_price numeric, last_price_sol numeric, last_mark_at timestamp with time zone, last_movement_at timestamp with time zone, opened_at timestamp with time zone, total_fees_sol numeric, net_pnl_pct numeric, take_profit_pct numeric, stop_loss_pct numeric, idle_exit_seconds integer, min_price_move_pct numeric, max_slippage_bps integer, live_armed boolean, enabled boolean, mode text, last_exit_order_id uuid, peak_net_pnl_pct numeric, trailing_distance_pct numeric)
 LANGUAGE sql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
  select p.id,p.telegram_id,p.wallet_id,p.mint,p.quantity,p.invested_sol,
         p.initial_invested_sol,p.realized_proceeds_sol,p.entry_price,
         p.last_mark_price,p.last_price_sol,p.last_mark_at,p.last_movement_at,
         p.opened_at,p.total_fees_sol,p.net_pnl_pct,s.take_profit_pct,
         s.stop_loss_pct,s.idle_exit_seconds,s.min_price_move_pct,
         s.max_slippage_bps,s.live_armed,s.enabled,s.mode,p.last_exit_order_id,
         p.peak_net_pnl_pct,public.sniper_adaptive_trailing_distance(p.peak_net_pnl_pct)
    from sniper.positions p
    left join sniper.user_settings s on s.telegram_id = p.telegram_id
   where p.status = 'open';
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_open_positions() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_open_positions() TO service_role;

CREATE OR REPLACE FUNCTION public.sniper_live_position_mark(p_mint text, p_price_sol numeric, p_observed_at timestamp with time zone DEFAULT NULL::timestamp with time zone)
 RETURNS integer
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
declare
  v_count integer;
  v_observed_at timestamptz := coalesce(p_observed_at,pg_catalog.now());
begin
  if p_mint is null or p_price_sol is null or p_price_sol <= 0 then
    raise exception 'invalid_live_position_mark';
  end if;
  update sniper.positions p
     set last_mark_price = p_price_sol,
         last_mark_at = v_observed_at,
         last_movement_at = case
           when p.last_price_sol is null or p.last_price_sol <= 0 then coalesce(p.last_movement_at,v_observed_at)
           when abs((p_price_sol / p.last_price_sol - 1) * 100) >= coalesce(s.min_price_move_pct,0.5) then v_observed_at
           else p.last_movement_at
         end,
         last_price_sol = p_price_sol,
         expected_exit_sol = p.quantity * p_price_sol,
         gross_pnl_sol = coalesce(p.realized_proceeds_sol,0) + (p.quantity * p_price_sol) - coalesce(p.initial_invested_sol,p.invested_sol),
         net_pnl_sol = coalesce(p.realized_proceeds_sol,0) + (p.quantity * p_price_sol) - coalesce(p.initial_invested_sol,p.invested_sol) - coalesce(p.total_fees_sol,0),
         net_pnl_pct = case
           when coalesce(p.initial_invested_sol,p.invested_sol) > 0
           then ((coalesce(p.realized_proceeds_sol,0) + (p.quantity * p_price_sol) - coalesce(p.initial_invested_sol,p.invested_sol) - coalesce(p.total_fees_sol,0)) / coalesce(p.initial_invested_sol,p.invested_sol)) * 100
           else 0 end,
         peak_net_pnl_pct = greatest(coalesce(p.peak_net_pnl_pct,0), case
           when coalesce(p.initial_invested_sol,p.invested_sol) > 0
           then ((coalesce(p.realized_proceeds_sol,0) + (p.quantity * p_price_sol) - coalesce(p.initial_invested_sol,p.invested_sol) - coalesce(p.total_fees_sol,0)) / coalesce(p.initial_invested_sol,p.invested_sol)) * 100
           else 0 end),
         updated_at = pg_catalog.now()
    from sniper.user_settings s
   where p.telegram_id = s.telegram_id
     and p.mint = p_mint
     and p.status = 'open';
  get diagnostics v_count = row_count;
  return v_count;
end;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_live_engine_health()
 RETURNS jsonb
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
  with checks as (
    select
      (pg_catalog.to_regclass('sniper.live_order_fills') is not null) as fill_ledger,
      exists(select 1 from information_schema.columns where table_schema='sniper' and table_name='live_orders' and column_name='wallet_id' and is_nullable='NO') as wallet_bound_orders,
      exists(select 1 from information_schema.columns where table_schema='sniper' and table_name='positions' and column_name='initial_invested_sol') as cost_basis,
      exists(select 1 from information_schema.columns where table_schema='sniper' and table_name='positions' and column_name='last_movement_at') as movement_tracking,
      (pg_catalog.to_regprocedure('public.sniper_live_order_prepare(bigint,uuid,text,text,numeric,text)') is not null) as order_prepare,
      (pg_catalog.to_regprocedure('public.sniper_live_order_transition(uuid,text,text,text,bigint)') is not null) as order_transition,
      (pg_catalog.to_regprocedure('public.sniper_live_order_wallet_secret(uuid)') is not null) as order_wallet_secret,
      (pg_catalog.to_regprocedure('public.sniper_live_position_apply_fill(uuid,numeric,numeric,numeric,bigint,timestamptz)') is not null) as fill_accounting,
      (pg_catalog.to_regprocedure('public.sniper_live_position_mark(text,numeric,timestamptz)') is not null) as price_marking,
      (pg_catalog.to_regprocedure('public.sniper_live_unfilled_confirmed_orders()') is not null) as fill_reconciliation,
      (pg_catalog.to_regprocedure('public.sniper_live_unknown_orders()') is not null) as unknown_order_reconciliation,
      (pg_catalog.to_regprocedure('public.sniper_live_entry_candidates()') is not null) as entry_candidates,
      (pg_catalog.to_regprocedure('public.sniper_live_open_positions()') is not null) as exit_monitoring,
      (pg_catalog.to_regprocedure('public.sniper_live_exit_retry_allowed(uuid,integer)') is not null) as exit_retry,
      (pg_catalog.to_regprocedure('public.sniper_live_position_note_exit_attempt(uuid,uuid)') is not null) as exit_attempt_recording,
      (
        exists(select 1 from information_schema.columns where table_schema='sniper' and table_name='positions' and column_name='peak_net_pnl_pct')
        and exists(select 1 from information_schema.columns where table_schema='sniper' and table_name='paper_positions' and column_name='peak_net_pnl_pct')
        and pg_catalog.to_regprocedure('public.sniper_adaptive_trailing_distance(numeric)') is not null
        and pg_catalog.strpos(pg_catalog.pg_get_functiondef('public.sniper_live_position_mark(text,numeric,timestamptz)'::regprocedure),'peak_net_pnl_pct') > 0
        and pg_catalog.strpos(pg_catalog.pg_get_functiondef('public.sniper_live_open_positions()'::regprocedure),'trailing_distance_pct') > 0
        and pg_catalog.strpos(pg_catalog.pg_get_functiondef('public.sniper_paper_engine_process(text)'::regprocedure),'trailing_stop') > 0
      ) as trailing_exit_tracking,
      (
        pg_catalog.strpos(pg_catalog.pg_get_functiondef('public.sniper_paper_engine_process(text)'::regprocedure),'min_buy_count') > 0
        and pg_catalog.strpos(pg_catalog.pg_get_functiondef('public.sniper_live_entry_candidates()'::regprocedure),'min_buy_count') > 0
      ) as entry_buy_count_filter,
      (
        pg_catalog.strpos(pg_catalog.pg_get_functiondef('public.sniper_paper_engine_process(text)'::regprocedure),'require_socials') > 0
        and pg_catalog.strpos(pg_catalog.pg_get_functiondef('public.sniper_live_entry_candidates()'::regprocedure),'require_socials') > 0
      ) as entry_social_filter
  )
  select pg_catalog.jsonb_build_object(
    'ready', fill_ledger and wallet_bound_orders and cost_basis and movement_tracking
      and order_prepare and order_transition and order_wallet_secret and fill_accounting
      and price_marking and fill_reconciliation and unknown_order_reconciliation and entry_candidates and exit_monitoring
      and exit_retry and exit_attempt_recording and entry_buy_count_filter and entry_social_filter
      and trailing_exit_tracking,
    'checks', pg_catalog.to_jsonb(checks)
  )
  from checks;
$function$;

REVOKE ALL ON FUNCTION public.sniper_live_engine_health() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_engine_health() TO service_role;
