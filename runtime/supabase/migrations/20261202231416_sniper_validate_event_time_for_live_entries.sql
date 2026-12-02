-- Apply event-time freshness to both Paper and Live entry candidate selection.
-- Delayed/replayed events are not fresh merely because the feed received them recently.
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
       and t.event_at>=v_now-interval '30 seconds'
       and t.event_at<=v_now+interval '5 seconds'
     order by t.event_at desc,t.received_at desc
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
$function$
;
CREATE OR REPLACE FUNCTION public.sniper_live_entry_candidates()
 RETURNS TABLE(telegram_id bigint, mint text, launch_at timestamp with time zone, entry_at timestamp with time zone, entry_price_sol numeric, entry_trader text, max_trade_sol numeric, max_slippage_bps integer)
 LANGUAGE sql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
  SELECT
    s.telegram_id,
    l.mint,
    l.event_at,
    stats.last_event_at,
    stats.last_price,
    stats.last_trader,
    s.max_trade_sol,
    s.max_slippage_bps
  FROM sniper.user_settings s
  JOIN sniper.wallets w
    ON w.telegram_id = s.telegram_id
   AND w.status = 'active'
   AND w.custody_mode = 'managed'
   AND w.vault_secret_id IS NOT NULL
  JOIN sniper.launches l
    ON l.event_at <= pg_catalog.now() - pg_catalog.make_interval(secs => s.buy_window_seconds)
  CROSS JOIN LATERAL (
    SELECT
      count(*) FILTER (WHERE t.side = 'buy') AS buy_count,
      count(DISTINCT t.trader) FILTER (WHERE t.side = 'buy' AND t.trader IS NOT NULL) AS distinct_buyers,
      count(*) FILTER (WHERE t.side = 'sell') AS sell_count,
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side = 'buy'), 0) AS buy_sol,
      coalesce(sum(t.sol_amount) FILTER (WHERE t.side = 'sell'), 0) AS sell_sol,
      (array_agg(t.price_sol ORDER BY t.event_at ASC, t.id ASC))[1] AS first_price,
      (array_agg(t.price_sol ORDER BY t.event_at DESC, t.id DESC))[1] AS last_price,
      (array_agg(t.side ORDER BY t.event_at DESC, t.id DESC))[1] AS last_side,
      (array_agg(t.event_at ORDER BY t.event_at DESC, t.id DESC))[1] AS last_event_at,
      (array_agg(t.received_at ORDER BY t.event_at DESC, t.id DESC))[1] AS last_received_at,
      (array_agg(t.trader ORDER BY t.event_at DESC, t.id DESC))[1] AS last_trader,
      max(t.price_sol) AS peak_price
    FROM sniper.token_trades t
    WHERE t.mint = l.mint
      AND t.price_sol > 0
      AND t.event_at >= l.event_at
      AND t.event_at <= l.event_at + pg_catalog.make_interval(secs => s.buy_window_seconds)
  ) stats
  WHERE s.mode = 'live'
    AND s.enabled = true
    AND s.live_armed = true
    AND s.live_confirmed_at IS NOT NULL
    AND stats.buy_count >= greatest(1, s.min_buy_count)
    AND stats.distinct_buyers >= 3
    AND stats.buy_count > stats.sell_count
    AND stats.buy_sol > stats.sell_sol
    AND stats.last_side = 'buy'
    AND stats.last_event_at IS NOT NULL
    AND stats.last_received_at >= pg_catalog.now() - interval '30 seconds'
    AND stats.last_received_at <= pg_catalog.now() + interval '5 seconds'
    AND stats.last_event_at >= pg_catalog.now() - interval '30 seconds'
    AND stats.last_event_at <= pg_catalog.now() + interval '5 seconds'
    AND stats.first_price IS NOT NULL
    AND stats.last_price > stats.first_price
    AND stats.last_price <= stats.first_price * 1.25
    AND stats.last_price >= stats.peak_price * 0.88
AND (
      NOT s.require_socials
      OR EXISTS (
        SELECT 1 FROM sniper.token_social_status ss
        WHERE ss.mint = l.mint AND ss.has_socials IS TRUE
      )
    )
    AND NOT EXISTS (
      SELECT 1 FROM sniper.positions p
      WHERE p.telegram_id = s.telegram_id
        AND p.mint = l.mint
    )
    AND NOT EXISTS (
      SELECT 1 FROM sniper.live_orders o
      WHERE o.telegram_id = s.telegram_id
        AND o.mint = l.mint
        AND o.side = 'buy'
    )
    AND (
      SELECT count(*) FROM sniper.positions p
      WHERE p.telegram_id = s.telegram_id
        AND p.status IN ('buy_pending', 'open', 'sell_pending')
    ) + (
      SELECT count(*) FROM sniper.live_orders o
      WHERE o.telegram_id = s.telegram_id
        AND o.side = 'buy'
        AND (
          o.status IN ('prepared', 'broadcasting', 'submitted', 'unknown')
          OR (
            o.status = 'confirmed'
            AND NOT EXISTS (
              SELECT 1 FROM sniper.live_order_fills f WHERE f.order_id = o.id
            )
          )
        )
    ) < s.max_open_positions
    AND NOT (
      s.max_daily_loss_sol > 0
      AND abs(least(0, coalesce((
        SELECT sum(p.net_pnl_sol) FILTER (WHERE p.net_pnl_sol < 0)
        FROM sniper.positions p
        WHERE p.telegram_id = s.telegram_id
          AND p.status = 'closed'
          AND p.closed_at >= pg_catalog.date_trunc('day', pg_catalog.now())
      ), 0))) >= s.max_daily_loss_sol
    )
    AND NOT (
      s.creator_policy = 'first'
      AND l.creator IS NOT NULL
      AND (SELECT count(*) FROM sniper.launches history WHERE history.creator = l.creator) > 1
    )
    AND NOT (
      s.creator_policy = 'repeat'
      AND (
        l.creator IS NULL
        OR (SELECT count(*) FROM sniper.launches history WHERE history.creator = l.creator) <= 1
      )
    )
  ORDER BY l.event_at ASC
  LIMIT 100;
$function$
;
