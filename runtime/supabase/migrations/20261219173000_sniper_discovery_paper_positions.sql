create table if not exists public.sniper_discovery_paper_positions (
  id uuid primary key default gen_random_uuid(),
  telegram_id bigint not null,
  mint text not null,
  token_symbol text,
  token_name text,
  buy_amount_sol numeric not null,
  entry_price_sol numeric not null,
  last_price_sol numeric not null,
  token_quantity numeric not null,
  net_pnl_sol numeric not null default 0,
  net_pnl_pct numeric not null default 0,
  status text not null default 'open' check (status in ('open','closed')),
  exit_reason text,
  source_keys text[] not null default '{}',
  entry_metrics jsonb not null default '{}'::jsonb,
  last_metrics jsonb not null default '{}'::jsonb,
  opened_at timestamptz not null default now(),
  closed_at timestamptz,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);
create unique index if not exists sniper_discovery_paper_one_open_mint
  on public.sniper_discovery_paper_positions (telegram_id,mint)
  where status='open';
create index if not exists sniper_discovery_paper_user_status
  on public.sniper_discovery_paper_positions (telegram_id,status,opened_at desc);
alter table public.sniper_discovery_paper_positions enable row level security;
revoke all on public.sniper_discovery_paper_positions from anon, authenticated;
grant select,insert,update,delete on public.sniper_discovery_paper_positions to service_role;

create or replace function public.sniper_discovery_paper_settings()
returns table (
  telegram_id bigint,
  enabled boolean,
  buy_amount_sol numeric,
  take_profit_pct numeric,
  stop_loss_pct numeric,
  max_open_positions integer,
  paper_fee_bps integer,
  paper_network_fee_sol numeric
)
language sql
security definer
set search_path = public, sniper, pg_temp
stable
as $$
  select d.telegram_id, d.enabled,
         least(greatest(d.max_lot_sol,0.0001),0.002) as buy_amount_sol,
         d.take_profit_pct, d.stop_loss_pct,
         6::integer as max_open_positions,
         100::integer as paper_fee_bps,
         0.00005::numeric as paper_network_fee_sol
  from sniper.dex_live_settings d
  where d.enabled is true
$$;
revoke all on function public.sniper_discovery_paper_settings() from public, anon, authenticated;
grant execute on function public.sniper_discovery_paper_settings() to service_role;
