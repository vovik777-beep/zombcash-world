-- Keep Smart Money refresh within the worker's request budget.
-- Discovery ingest already refreshes candidate metrics (with a 3-minute throttle).
-- Avoid rescanning every candidate on every Smart Money sweep and keep the
-- trade-history intake index-friendly by using normalized stored side values.
-- Smart Money wallet scoring and copy-signal shadow feed.
-- Bounded batch ingestion only; no per-trade trigger and no live-order execution.
create schema if not exists sniper;

create table if not exists public.sniper_smart_money_trade_observations (
  signature text primary key,
  mint text not null,
  trader text not null,
  side text not null check (side in ('buy','sell')),
  sol_amount numeric not null,
  token_amount numeric not null,
  event_at timestamptz not null,
  received_at timestamptz not null,
  source text not null default 'unknown'
);
create index if not exists smart_money_observations_wallet_time_idx
  on public.sniper_smart_money_trade_observations(trader,event_at desc);
create index if not exists smart_money_observations_mint_time_idx
  on public.sniper_smart_money_trade_observations(mint,event_at desc);
create index if not exists smart_money_observations_recent_idx
  on public.sniper_smart_money_trade_observations(event_at desc);

create table if not exists public.sniper_smart_money_wallet_scores (
  wallet text primary key,
  closed_mints integer not null default 0,
  winning_mints integer not null default 0,
  losing_mints integer not null default 0,
  estimated_realized_pnl_sol numeric not null default 0,
  win_rate numeric not null default 0,
  score numeric not null default 0,
  qualified boolean not null default false,
  last_trade_at timestamptz,
  updated_at timestamptz not null default now()
);
create index if not exists smart_money_wallet_scores_rank_idx
  on public.sniper_smart_money_wallet_scores(qualified,score desc,updated_at desc);

create table if not exists public.sniper_smart_money_copy_signals (
  signature text primary key references public.sniper_smart_money_trade_observations(signature) on delete cascade,
  wallet text not null,
  mint text not null,
  event_at timestamptz not null,
  wallet_score numeric not null,
  wallet_win_rate numeric not null,
  market_liquidity_usd numeric not null default 0,
  market_volume_h1_usd numeric not null default 0,
  status text not null default 'shadow_only'
    check (status in ('shadow_only','rejected_stale','rejected_wallet','reviewed')),
  created_at timestamptz not null default now()
);
create index if not exists smart_money_copy_signals_recent_idx
  on public.sniper_smart_money_copy_signals(event_at desc);

alter table public.sniper_smart_money_trade_observations enable row level security;
alter table public.sniper_smart_money_wallet_scores enable row level security;
alter table public.sniper_smart_money_copy_signals enable row level security;
revoke all on public.sniper_smart_money_trade_observations,public.sniper_smart_money_wallet_scores,
  public.sniper_smart_money_copy_signals from public,anon,authenticated;
grant select,insert,update,delete on public.sniper_smart_money_trade_observations to service_role;
grant select,insert,update,delete on public.sniper_smart_money_wallet_scores to service_role;
grant select,insert,update,delete on public.sniper_smart_money_copy_signals to service_role;

create or replace function public.sniper_smart_money_refresh()
returns jsonb
language plpgsql
security invoker
set search_path = ''
as $$
declare
  v_ingested integer := 0;
  v_wallets integer := 0;
  v_signals integer := 0;
begin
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
      and tt.trader is not null and tt.signature is not null
      and tt.side in ('buy','sell')
      and tt.sol_amount>0 and tt.token_amount>0
      -- Drain the 30-day backlog in non-overlapping batches, then keep up
      -- with new trades. Without this anti-join every refresh repeats the
      -- same newest 10k rows and permanently misses the rest.
      and not exists (
        select 1 from public.sniper_smart_money_trade_observations seen
        where seen.signature=tt.signature
      )
    order by tt.received_at desc
    limit 10000
  ) t
  on conflict(signature) do nothing;
  get diagnostics v_ingested = row_count;

  -- Per-wallet/per-mint VWAP approximation. This is a ranking signal, not
  -- an audited tax-lot ledger; only completed buy+sell cycles are considered.
  -- Recompute qualification as a complete snapshot. Wallets omitted by the
  -- bounded rolling sample must not retain an old qualified=true flag.
  update public.sniper_smart_money_wallet_scores
     set qualified=false, updated_at=pg_catalog.now()
   where qualified=true;

  with per_mint as (
    select trader,mint,
      sum(token_amount) filter(where side='buy') as bought_tokens,
      sum(sol_amount) filter(where side='buy') as buy_sol,
      sum(token_amount) filter(where side='sell') as sold_tokens,
      sum(sol_amount) filter(where side='sell') as sell_sol,
      max(event_at) as last_trade_at
    from (
      select trader,mint,side,sol_amount,token_amount,event_at
      from public.sniper_smart_money_trade_observations
      where event_at >= pg_catalog.now()-interval '30 days'
      order by event_at desc
      limit 250000
    ) observed
    group by trader,mint
    having sum(token_amount) filter(where side='buy')>0
       and sum(token_amount) filter(where side='sell')>0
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
    (closed_mints>=30 and wins::numeric/greatest(closed_mints,1)>=0.55 and pnl>0),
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
  join public.sniper_smart_money_wallet_scores s on s.wallet=o.trader and s.qualified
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

  -- Keep the observer bounded; retain enough history for a rolling 30-day score.
  delete from public.sniper_smart_money_trade_observations
    where event_at < pg_catalog.now()-interval '30 days';
  delete from public.sniper_smart_money_copy_signals
    where created_at < pg_catalog.now()-interval '30 days';

  return pg_catalog.jsonb_build_object(
    'ingested',v_ingested,'wallets_updated',v_wallets,'signals_created',v_signals,
    'mode','shadow_only','live_execution',false
  );
end;
$$;
revoke all on function public.sniper_smart_money_refresh() from public,anon,authenticated;
grant execute on function public.sniper_smart_money_refresh() to service_role;
