alter table public.sniper_discovery_candidates
  add column if not exists max_buyer_share_5m numeric not null default 0;

create or replace function public.sniper_discovery_refresh_metrics()
returns integer
language plpgsql
security invoker
set search_path = public, sniper, pg_temp
as $$
declare
  v_count integer := 0;
begin
  with trade_metrics as (
    select
      t.mint,
      count(distinct t.trader) filter (where lower(t.side) in ('buy','b') and t.event_at >= now() - interval '5 minutes')::integer as buyers_5m,
      count(distinct t.trader) filter (where lower(t.side) in ('buy','b') and t.event_at >= now() - interval '15 minutes')::integer as buyers_15m,
      coalesce(sum(t.sol_amount) filter (where lower(t.side) in ('buy','b') and t.event_at >= now() - interval '5 minutes'),0) as buy_sol_5m,
      coalesce(sum(t.sol_amount) filter (where lower(t.side) in ('sell','s') and t.event_at >= now() - interval '5 minutes'),0) as sell_sol_5m,
      max(t.event_at) as last_trade_at
    from sniper.token_trades t
    join public.sniper_discovery_candidates c on c.mint=t.mint
    where t.event_at >= now() - interval '15 minutes' and nullif(t.trader,'') is not null
    group by t.mint
  ),
  wallet_buys as (
    select mint, trader, sum(sol_amount) as wallet_buy_sol
    from sniper.token_trades
    where lower(side) in ('buy','b') and event_at >= now() - interval '5 minutes'
      and nullif(trader,'') is not null
    group by mint, trader
  ),
  concentration as (
    select mint,
      case when sum(wallet_buy_sol)>0 then max(wallet_buy_sol)/sum(wallet_buy_sol) else 0 end as max_share
    from wallet_buys group by mint
  )
  update public.sniper_discovery_candidates c set
    independent_buyers_5m = coalesce(m.buyers_5m,0),
    independent_buyers_15m = coalesce(m.buyers_15m,0),
    buy_sol_5m = coalesce(m.buy_sol_5m,0),
    sell_sol_5m = coalesce(m.sell_sol_5m,0),
    max_buyer_share_5m = coalesce(w.max_share,0),
    last_trade_at = m.last_trade_at,
    shadow_eligible = (
      c.liquidity_usd >= 5000 and c.volume_h1_usd >= 3000 and c.buys_m5 >= 4
      and coalesce(m.buyers_5m,0) >= 3 and c.buys_m5 > c.sells_m5
      and coalesce(m.buy_sol_5m,0) >= 1.5 * greatest(coalesce(m.sell_sol_5m,0),0.001)
      and coalesce(w.max_share,0) <= 0.65
      and c.change_m5_pct > 0 and c.change_m5_pct <= 25
    ),
    shadow_score = (
      least(coalesce(m.buyers_5m,0),20)*3 + least(c.buys_m5,30)
      + least(c.liquidity_usd/1000,30) + least(c.volume_h1_usd/1000,20)
      + greatest(0,least(c.change_m5_pct,15))
      - greatest(0,coalesce(w.max_share,0)-0.50)*100
    ),
    status = case when (
      c.liquidity_usd >= 5000 and c.volume_h1_usd >= 3000 and c.buys_m5 >= 4
      and coalesce(m.buyers_5m,0) >= 3 and c.buys_m5 > c.sells_m5
      and coalesce(m.buy_sol_5m,0) >= 1.5 * greatest(coalesce(m.sell_sol_5m,0),0.001)
      and coalesce(w.max_share,0) <= 0.65
      and c.change_m5_pct > 0 and c.change_m5_pct <= 25
    ) then 'shadow_eligible' else 'shadow_watch' end,
    updated_at = now()
  from trade_metrics m
  left join concentration w on w.mint=m.mint
  where c.mint=m.mint;
  get diagnostics v_count = row_count;
  delete from public.sniper_discovery_candidates where last_seen_at < now() - interval '7 days';
  return v_count;
end;
$$;

revoke all on function public.sniper_discovery_refresh_metrics() from public, anon, authenticated;
grant execute on function public.sniper_discovery_refresh_metrics() to service_role;
