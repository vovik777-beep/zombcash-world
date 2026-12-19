-- Recompute active-candidate metrics from observed trade data; retain all existing qualification predicates and permissions.
SET LOCAL lock_timeout='3s';
CREATE OR REPLACE FUNCTION public.sniper_discovery_refresh_metrics()
 RETURNS integer
 LANGUAGE plpgsql
 SET search_path TO 'public', 'sniper', 'pg_temp'
AS $function$
declare
  v_count integer := 0;
begin
  with candidate_set as (
    select mint from public.sniper_discovery_candidates
    where last_seen_at >= now() - interval '20 minutes'
  ),
  trade_metrics as (
    select
      t.mint,
      count(distinct t.trader) filter (where lower(t.side) in ('buy','b') and t.event_at >= now() - interval '5 minutes')::integer as buyers_5m,
      count(distinct t.trader) filter (where lower(t.side) in ('buy','b') and t.event_at >= now() - interval '15 minutes')::integer as buyers_15m,
      coalesce(sum(t.sol_amount) filter (where lower(t.side) in ('buy','b') and t.event_at >= now() - interval '5 minutes'),0) as buy_sol_5m,
      coalesce(sum(t.sol_amount) filter (where lower(t.side) in ('sell','s') and t.event_at >= now() - interval '5 minutes'),0) as sell_sol_5m,
      max(t.event_at) as last_trade_at
    from sniper.token_trades t join candidate_set c on c.mint=t.mint
    where t.event_at >= now() - interval '15 minutes' and nullif(t.trader,'') is not null
    group by t.mint
  ),
  wallet_buys as (
    select t.mint, t.trader, sum(t.sol_amount) as wallet_buy_sol
    from sniper.token_trades t join candidate_set c on c.mint=t.mint
    where lower(t.side) in ('buy','b') and t.event_at >= now() - interval '5 minutes'
      and nullif(t.trader,'') is not null
    group by t.mint, t.trader
  ),
  concentration as (
    select mint, case when sum(wallet_buy_sol)>0 then max(wallet_buy_sol)/sum(wallet_buy_sol) else 0 end as max_share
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
  from candidate_set b
  left join trade_metrics m on m.mint=b.mint
  left join concentration w on w.mint=b.mint
  where c.mint=b.mint;
  get diagnostics v_count = row_count;
  -- An inactive candidate must not retain a stale eligibility flag.
  with stale as (
    select mint from public.sniper_discovery_candidates
    where shadow_eligible is true and last_seen_at < now() - interval '20 minutes'
    order by last_seen_at limit 250 for update skip locked
  )
  update public.sniper_discovery_candidates c
  set shadow_eligible=false, status='shadow_watch', updated_at=now()
  from stale s where c.mint=s.mint;
  -- Keep retention bounded even if the discovery worker was offline.
  with old as (
    select mint from public.sniper_discovery_candidates
    where last_seen_at < now() - interval '7 days'
    order by last_seen_at limit 500 for update skip locked
  )
  delete from public.sniper_discovery_candidates c using old o where c.mint=o.mint;
  return v_count;
end;
$function$;
CREATE OR REPLACE FUNCTION public.sniper_discovery_ingest_batch(p_rows jsonb)
 RETURNS integer
 LANGUAGE plpgsql
 SET search_path TO 'public', 'sniper', 'pg_temp'
AS $function$
declare
  v_count integer := 0;
  v_last_refresh timestamptz;
begin
  insert into public.sniper_discovery_state(state_key,last_metrics_refresh_at)
  values ('metrics', null)
  on conflict (state_key) do nothing;
  select last_metrics_refresh_at into v_last_refresh
  from public.sniper_discovery_state
  where state_key='metrics'
  for update;
  -- Serialize ingestion before touching candidate rows, avoiding opposing locks
  -- when the fast and general workers persist at the same moment.
  v_count := public.sniper_discovery_upsert_batch(p_rows);
  if v_last_refresh is null or v_last_refresh < now() - interval '60 seconds' then
    perform public.sniper_discovery_refresh_metrics();
    update public.sniper_discovery_state
       set last_metrics_refresh_at=now(), updated_at=now()
     where state_key='metrics';
  end if;
  return v_count;
end;
$function$;
