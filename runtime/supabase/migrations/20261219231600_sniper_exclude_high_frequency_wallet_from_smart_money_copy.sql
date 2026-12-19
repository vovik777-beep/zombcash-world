-- Production migration: 20261219184525.
-- Explicit operator request: exclude one high-frequency wallet from Smart Money copy only.
-- Keep wallet observations and ranking analytics; do not modify balances, orders, or trade limits.
SET LOCAL lock_timeout='3s';
CREATE OR REPLACE FUNCTION public.sniper_smart_money_refresh()
 RETURNS jsonb
 LANGUAGE plpgsql
 SET search_path TO ''
AS $function$
declare
  v_ingested integer := 0;
  v_wallets integer := 0;
  v_signals integer := 0;
  v_score_floor timestamptz;
  v_pruned integer := 0;
  v_last_score timestamptz;
  -- Operator exclusion: high-frequency wallet is still measured but never qualified for copy.
  v_excluded_wallet constant text := 'BwWK17cbHxwWBKZkUYvzxLcNQ1YVyaFezduWbtm2de6s';
begin
  if not pg_catalog.pg_try_advisory_xact_lock(83204922::bigint) then
    return pg_catalog.jsonb_build_object('ingested',0,'wallets_updated',0,'signals_created',0,'busy',true,'mode','shadow_only','live_execution',false);
  end if;
  select max(updated_at) into v_last_score from public.sniper_smart_money_wallet_scores;
  if v_last_score is null or v_last_score < pg_catalog.now()-interval '3 minutes' then
  -- Per-wallet/per-mint VWAP approximation. This is a ranking signal, not
  -- an audited tax-lot ledger; only completed buy+sell cycles are considered.
  -- Recompute qualification as a complete snapshot. Wallets omitted by the
  -- bounded rolling sample must not retain an old qualified=true flag.
  update public.sniper_smart_money_wallet_scores
     set qualified=false, updated_at=pg_catalog.now()
   where qualified=true;

  with observed as materialized (
    select trader,mint,side,sol_amount,token_amount,event_at
    from public.sniper_smart_money_trade_observations
    where event_at >= pg_catalog.now()-interval '30 days'
    order by event_at desc
    limit 250000
  ), possible_qualified as materialized (
    -- Thirty closed mints require at least thirty BUY and thirty SELL rows.
    -- This is a necessary condition only; the original 30-mint, win-rate,
    -- PnL and Discovery qualification checks remain unchanged below.
    select trader from observed
    group by trader
    having count(*) filter(where side='buy') >= 30
       and count(*) filter(where side='sell') >= 30
  ), per_mint as (
    select o.trader,o.mint,
      sum(o.token_amount) filter(where o.side='buy') as bought_tokens,
      sum(o.sol_amount) filter(where o.side='buy') as buy_sol,
      sum(o.token_amount) filter(where o.side='sell') as sold_tokens,
      sum(o.sol_amount) filter(where o.side='sell') as sell_sol,
      max(o.event_at) as last_trade_at
    from observed o join possible_qualified q on q.trader=o.trader
    group by o.trader,o.mint
    having sum(o.token_amount) filter(where o.side='buy')>0
       and sum(o.token_amount) filter(where o.side='sell')>0
  ), closed as (
    select trader,mint,last_trade_at,
      least(bought_tokens,sold_tokens) as matched_tokens,
      (least(bought_tokens,sold_tokens) * (sell_sol/nullif(sold_tokens,0)
        - buy_sol/nullif(bought_tokens,0))) as pnl
    from per_mint
  ), ranked as (
    select trader,count(*)::integer as closed_mints,
      count(*) filter(where pnl>0)::integer as wins,
      count(*) filter(where pnl<0)::integer as losses,
      sum(pnl) as pnl,
      max(last_trade_at) as last_trade_at
    from closed
    group by trader
  )
  insert into public.sniper_smart_money_wallet_scores
    (wallet,closed_mints,winning_mints,losing_mints,estimated_realized_pnl_sol,
     win_rate,score,qualified,last_trade_at,updated_at)
  select trader,closed_mints,wins,losses,pnl,
    case when closed_mints>0 then wins::numeric/closed_mints else 0 end,
    round((wins::numeric/greatest(closed_mints,1))*100
      + least(closed_mints,200)*0.1
      + greatest(least(pnl,1),-1)*10,2),
    (closed_mints>=30 and wins::numeric/greatest(closed_mints,1)>=0.55 and pnl>0 and trader<>v_excluded_wallet),
    last_trade_at,pg_catalog.now()
  from ranked
  on conflict(wallet) do update set
    closed_mints=excluded.closed_mints,winning_mints=excluded.winning_mints,
    losing_mints=excluded.losing_mints,estimated_realized_pnl_sol=excluded.estimated_realized_pnl_sol,
    win_rate=excluded.win_rate,score=excluded.score,qualified=excluded.qualified,
    last_trade_at=excluded.last_trade_at,updated_at=excluded.updated_at;
  get diagnostics v_wallets = row_count;

  -- Record only recent BUYs by qualified wallets. These remain shadow signals:
  -- they do not create an order and cannot bypass the existing Sniper candidate mux.
  insert into public.sniper_smart_money_copy_signals
    (signature,wallet,mint,event_at,wallet_score,wallet_win_rate,
     market_liquidity_usd,market_volume_h1_usd,status)
  select o.signature,o.trader,o.mint,o.event_at,s.score,s.win_rate,
         dc.liquidity_usd,dc.volume_h1_usd,'shadow_only'
  from public.sniper_smart_money_trade_observations o
  join public.sniper_smart_money_wallet_scores s on s.wallet=o.trader and s.qualified and o.trader<>v_excluded_wallet
  join public.sniper_discovery_candidates dc
    on dc.mint=o.mint
   and dc.shadow_eligible is true
   and dc.status='shadow_eligible'
   and dc.last_seen_at >= pg_catalog.now()-interval '10 minutes'
  where o.side='buy'
    and o.event_at >= pg_catalog.now()-interval '180 seconds'
    -- Explicitly repeat the shared Discovery gates as a fail-closed guard.
    and dc.liquidity_usd >= 5000
    and dc.volume_h1_usd >= 3000
    and dc.buys_m5 >= 4
    and dc.independent_buyers_5m >= 3
    and dc.buys_m5 > dc.sells_m5
    and dc.buy_sol_5m >= 1.5 * greatest(dc.sell_sol_5m,0.001)
    and dc.max_buyer_share_5m <= 0.65
    and dc.change_m5_pct > 0 and dc.change_m5_pct <= 25
  on conflict(signature) do nothing;
  get diagnostics v_signals = row_count;


    if v_wallets>0 then
      return pg_catalog.jsonb_build_object('ingested',0,'wallets_updated',v_wallets,'signals_created',v_signals,'pruned_observations',0,'phase','score','mode','shadow_only','live_execution',false);
    end if;
    -- If there are no scoreable wallets yet, continue into small ingestion.
  end if;
  -- Scoring already samples the newest 250k observations. Do not re-ingest
  -- older observations that cannot participate in that sample.
  select event_at into v_score_floor
  from public.sniper_smart_money_trade_observations
  where event_at >= pg_catalog.now()-interval '30 days'
  order by event_at desc
  offset 249999 limit 1;

  -- Refresh the shared Discovery gates immediately before evaluating Smart Money
  -- signals. A wallet BUY is never allowed to bypass the common token checks.

  -- Ingest the recent observed trade stream across all subscribed mints.
  -- Do not require a mint to remain in the active Discovery candidate list:
  -- that narrow join would systematically exclude older observed wallets.
  insert into public.sniper_smart_money_trade_observations
    (signature,mint,trader,side,sol_amount,token_amount,event_at,received_at,source)
  select t.signature,t.mint,t.trader,lower(t.side),t.sol_amount,t.token_amount,
         t.event_at,t.received_at,coalesce(t.source,'unknown')
  from (
    select tt.*
    from sniper.token_trades tt
    where tt.received_at >= pg_catalog.now()-interval '30 days'
      and tt.event_at >= greatest(coalesce(v_score_floor, pg_catalog.now()-interval '30 days'), pg_catalog.now()-interval '30 days')
      and tt.trader is not null and tt.signature is not null
      and tt.side in ('buy','sell')
      and tt.sol_amount>0 and tt.token_amount>0
      -- Drain the 30-day backlog in non-overlapping batches, then keep up
      -- with new trades. Without this anti-join every refresh repeats the
      -- same newest rows and permanently misses the rest.
      and not exists (
        select 1 from public.sniper_smart_money_trade_observations seen
        where seen.signature=tt.signature
      )
    order by tt.received_at desc
    limit 1500
  ) t
  on conflict(signature) do nothing;
  get diagnostics v_ingested = row_count;


  -- Keep the observer bounded; retain enough history for a rolling 30-day score.
  with victims as (
    select signature from public.sniper_smart_money_trade_observations
    where event_at < greatest(coalesce(v_score_floor, pg_catalog.now()-interval '30 days'), pg_catalog.now()-interval '30 days')
    order by event_at asc, signature
    limit 3000 for update skip locked
  )
  delete from public.sniper_smart_money_trade_observations o
  using victims v where o.signature=v.signature;
  get diagnostics v_pruned = row_count;
  with old_signals as (select signature from public.sniper_smart_money_copy_signals where created_at < pg_catalog.now()-interval '30 days' limit 1000 for update skip locked)
  delete from public.sniper_smart_money_copy_signals s using old_signals s2 where s.signature=s2.signature;


  return pg_catalog.jsonb_build_object('ingested',v_ingested,'wallets_updated',v_wallets,'signals_created',v_signals,'pruned_observations',v_pruned,'phase','ingest','batch_size',1500,'mode','shadow_only','live_execution',false);
end;
$function$;
CREATE OR REPLACE FUNCTION public.sniper_live_smart_money_entry_candidates()
 RETURNS TABLE(telegram_id bigint, mint text, launch_at timestamp with time zone, entry_at timestamp with time zone, entry_price_sol numeric, entry_trader text, max_trade_sol numeric, max_slippage_bps integer)
 LANGUAGE sql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
with source_gate as materialized (
  select coalesce((select s.enabled from public.sniper_smart_money_source_settings s where s.singleton is true limit 1), false) as enabled
),
eligible_discovery as materialized (
  select dc.* from public.sniper_discovery_candidates dc
  where dc.shadow_eligible is true and dc.status = 'shadow_eligible'
    and dc.last_seen_at >= pg_catalog.now() - interval '10 minutes'
    and dc.liquidity_usd >= 5000 and dc.volume_h1_usd >= 3000
    and dc.buys_m5 >= 4 and dc.independent_buyers_5m >= 3
    and dc.buys_m5 > dc.sells_m5
    and dc.buy_sol_5m >= 1.5 * greatest(dc.sell_sol_5m, 0.001)
    and dc.max_buyer_share_5m <= 0.65
    and dc.change_m5_pct > 0 and dc.change_m5_pct <= 25
),
recent_wallet_buys as materialized (
  select distinct on (t.mint) t.mint,t.event_at,t.received_at,t.price_sol,t.trader
  from sniper.token_trades t
  join public.sniper_smart_money_wallet_scores ws
    on ws.wallet=t.trader and ws.qualified is true
   and ws.updated_at >= pg_catalog.now() - interval '10 minutes'
  join eligible_discovery dc on dc.mint=t.mint
  cross join source_gate sg
  where sg.enabled is true and t.side='buy' and t.trader <> 'BwWK17cbHxwWBKZkUYvzxLcNQ1YVyaFezduWbtm2de6s'
    and t.price_sol>0 and t.sol_amount>0 and t.token_amount>0 and t.trader is not null
    and t.event_at between pg_catalog.now()-interval '15 seconds' and pg_catalog.now()+interval '5 seconds'
    and t.received_at between pg_catalog.now()-interval '15 seconds' and pg_catalog.now()+interval '5 seconds'
    and t.received_at-t.event_at between interval '-2 seconds' and interval '15 seconds'
  order by t.mint,t.event_at desc,t.id desc
)
select s.telegram_id,b.mint,coalesce(c.closed_at,l.event_at,dc.first_seen_at,b.event_at),
       b.event_at,b.price_sol,b.trader,s.max_trade_sol,s.max_slippage_bps
from recent_wallet_buys b
join eligible_discovery dc on dc.mint=b.mint
join sniper.user_settings s on s.mode='live' and s.enabled is true
  and s.live_armed is true and s.live_confirmed_at is not null and s.max_trade_sol>0
join sniper.dex_live_settings opt on opt.telegram_id=s.telegram_id
  and opt.enabled is true and s.max_trade_sol<=opt.max_lot_sol
join sniper.wallets w on w.telegram_id=s.telegram_id and w.status='active'
  and w.custody_mode='managed' and w.vault_secret_id is not null
left join sniper.launches l on l.mint=b.mint
left join lateral (
  select max(p.closed_at) as closed_at from sniper.positions p
  where p.telegram_id=s.telegram_id and p.mint=b.mint and p.status='closed'
) c on true
where (not s.exclude_mayhem or l.is_mayhem is not true)
  and (not s.require_socials or exists(select 1 from sniper.token_social_status ss where ss.mint=b.mint and ss.has_socials is true))
  and not (s.creator_policy='first' and (l.creator is null or (select count(*) from sniper.launches h where h.creator=l.creator)>1))
  and not (s.creator_policy='repeat' and (l.creator is null or (select count(*) from sniper.launches h where h.creator=l.creator)<=1))
  and (c.closed_at is null or (opt.allow_reentry is true and b.event_at>c.closed_at))
  and not exists (
    select 1 from (
      select p.net_pnl_sol,p.closed_at from sniper.positions p
      where p.telegram_id=s.telegram_id and p.mint=b.mint and p.status='closed' and p.closed_at is not null
      order by p.closed_at desc,p.id desc limit 2
    ) recent
    having count(*)=2 and bool_and(coalesce(recent.net_pnl_sol,0)<0)
      and max(recent.closed_at)>pg_catalog.now()-interval '5 minutes'
  )
  and not exists (
    select 1 from sniper.positions p where p.telegram_id=s.telegram_id and p.mint=b.mint
      and p.status in ('buy_pending','open','sell_pending','parked')
  )
  and not exists (
    select 1 from sniper.live_orders o where o.telegram_id=s.telegram_id and o.mint=b.mint and o.side='buy'
      and (o.status in ('prepared','broadcasting','submitted','unknown')
        or (o.status='confirmed' and not exists(select 1 from sniper.live_order_fills f where f.order_id=o.id)))
  )
  and not exists (
    select 1 from sniper.dex_entry_orders r where r.telegram_id=s.telegram_id and r.mint=b.mint
      and r.cycle_at=coalesce(c.closed_at,'epoch'::timestamptz)
  )
  and (
    (select count(*) from sniper.positions p where p.telegram_id=s.telegram_id and p.status in ('buy_pending','open','sell_pending'))
    +
    (select count(*) from sniper.live_orders o where o.telegram_id=s.telegram_id and o.side='buy'
      and (o.status in ('prepared','broadcasting','submitted','unknown')
        or (o.status='confirmed' and not exists(select 1 from sniper.live_order_fills f where f.order_id=o.id))))
  ) < s.max_open_positions
order by b.event_at desc,dc.shadow_score desc nulls last,b.mint
limit 50;
$function$;
UPDATE public.sniper_smart_money_wallet_scores SET qualified=false WHERE wallet='BwWK17cbHxwWBKZkUYvzxLcNQ1YVyaFezduWbtm2de6s' AND qualified IS TRUE;
