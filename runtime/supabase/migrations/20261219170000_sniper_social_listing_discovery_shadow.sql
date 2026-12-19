create table if not exists public.sniper_discovery_candidates (
  mint text primary key check (mint ~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'),
  token_name text,
  token_symbol text,
  pair_address text,
  dex_id text,
  quote_mint text,
  price_usd numeric,
  liquidity_usd numeric not null default 0,
  volume_m5_usd numeric not null default 0,
  volume_h1_usd numeric not null default 0,
  buys_m5 integer not null default 0,
  sells_m5 integer not null default 0,
  change_m5_pct numeric not null default 0,
  market_cap_usd numeric,
  source_keys text[] not null default '{}',
  source_details jsonb not null default '{}'::jsonb,
  source_mentions integer not null default 0,
  independent_buyers_5m integer not null default 0,
  independent_buyers_15m integer not null default 0,
  buy_sol_5m numeric not null default 0,
  sell_sol_5m numeric not null default 0,
  shadow_eligible boolean not null default false,
  shadow_score numeric not null default 0,
  status text not null default 'shadow_watch',
  first_seen_at timestamptz not null default now(),
  last_seen_at timestamptz not null default now(),
  last_trade_at timestamptz,
  updated_at timestamptz not null default now()
);

create index if not exists sniper_discovery_candidates_recent_idx
  on public.sniper_discovery_candidates (last_seen_at desc);
create index if not exists sniper_discovery_candidates_shadow_idx
  on public.sniper_discovery_candidates (shadow_eligible, last_seen_at desc);

alter table public.sniper_discovery_candidates enable row level security;
revoke all on public.sniper_discovery_candidates from anon, authenticated;
grant select, insert, update, delete on public.sniper_discovery_candidates to service_role;

create or replace function public.sniper_discovery_upsert_batch(p_rows jsonb)
returns integer
language plpgsql
security invoker
set search_path = public, pg_temp
as $$
declare
  v_count integer := 0;
begin
  if jsonb_typeof(p_rows) <> 'array' or jsonb_array_length(p_rows) > 250 then
    raise exception 'invalid_discovery_batch';
  end if;
  insert into public.sniper_discovery_candidates as current (
    mint, token_name, token_symbol, pair_address, dex_id, quote_mint,
    price_usd, liquidity_usd, volume_m5_usd, volume_h1_usd,
    buys_m5, sells_m5, change_m5_pct, market_cap_usd,
    source_keys, source_details, source_mentions, last_seen_at, updated_at
  )
  select
    x.mint, left(x.token_name, 96), left(x.token_symbol, 24),
    left(x.pair_address, 128), left(x.dex_id, 48), left(x.quote_mint, 64),
    x.price_usd, greatest(coalesce(x.liquidity_usd,0),0),
    greatest(coalesce(x.volume_m5_usd,0),0), greatest(coalesce(x.volume_h1_usd,0),0),
    greatest(coalesce(x.buys_m5,0),0), greatest(coalesce(x.sells_m5,0),0),
    coalesce(x.change_m5_pct,0), x.market_cap_usd,
    coalesce(x.source_keys, '{}'), coalesce(x.source_details, '{}'::jsonb),
    greatest(coalesce(x.source_mentions,0),0), now(), now()
  from jsonb_to_recordset(p_rows) as x(
    mint text, token_name text, token_symbol text, pair_address text, dex_id text,
    quote_mint text, price_usd numeric, liquidity_usd numeric, volume_m5_usd numeric,
    volume_h1_usd numeric, buys_m5 integer, sells_m5 integer, change_m5_pct numeric,
    market_cap_usd numeric, source_keys text[], source_details jsonb, source_mentions integer
  )
  where x.mint ~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'
  on conflict (mint) do update set
    token_name = coalesce(excluded.token_name, current.token_name),
    token_symbol = coalesce(excluded.token_symbol, current.token_symbol),
    pair_address = coalesce(excluded.pair_address, current.pair_address),
    dex_id = coalesce(excluded.dex_id, current.dex_id),
    quote_mint = coalesce(excluded.quote_mint, current.quote_mint),
    price_usd = coalesce(excluded.price_usd, current.price_usd),
    liquidity_usd = excluded.liquidity_usd,
    volume_m5_usd = excluded.volume_m5_usd,
    volume_h1_usd = excluded.volume_h1_usd,
    buys_m5 = excluded.buys_m5,
    sells_m5 = excluded.sells_m5,
    change_m5_pct = excluded.change_m5_pct,
    market_cap_usd = coalesce(excluded.market_cap_usd, current.market_cap_usd),
    source_keys = (select array_agg(distinct s) from unnest(current.source_keys || excluded.source_keys) s),
    source_details = current.source_details || excluded.source_details,
    source_mentions = greatest(current.source_mentions, excluded.source_mentions),
    last_seen_at = now(),
    updated_at = now();
  get diagnostics v_count = row_count;
  return v_count;
end;
$$;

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
    select mint, case when sum(wallet_buy_sol)>0 then max(wallet_buy_sol)/sum(wallet_buy_sol) else 0 end as max_share
    from wallet_buys group by mint
  )
  update public.sniper_discovery_candidates c set
    independent_buyers_5m = coalesce(m.buyers_5m,0),
    independent_buyers_15m = coalesce(m.buyers_15m,0),
    buy_sol_5m = coalesce(m.buy_sol_5m,0),
    sell_sol_5m = coalesce(m.sell_sol_5m,0),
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
  from trade_metrics m left join concentration w on w.mint=m.mint
  where c.mint=m.mint;
  get diagnostics v_count = row_count;
  delete from public.sniper_discovery_candidates where last_seen_at < now() - interval '7 days';
  return v_count;
end;
$$;

revoke all on function public.sniper_discovery_upsert_batch(jsonb) from public, anon, authenticated;
revoke all on function public.sniper_discovery_refresh_metrics() from public, anon, authenticated;
grant execute on function public.sniper_discovery_upsert_batch(jsonb) to service_role;
grant execute on function public.sniper_discovery_refresh_metrics() to service_role;
