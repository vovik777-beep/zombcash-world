-- Independent Smart Money paper positions with autonomous SL/TP/trailing exits.
-- Shadow only: virtual notional, no live orders, no user risk settings changed.
create table if not exists public.sniper_smart_money_shadow_positions (
  id uuid primary key default gen_random_uuid(),
  signal_signature text not null unique references public.sniper_smart_money_copy_signals(signature) on delete cascade,
  wallet text not null,
  mint text not null,
  virtual_notional_sol numeric not null default 1.0 check (virtual_notional_sol > 0),
  entry_price_sol numeric not null check (entry_price_sol > 0),
  last_price_sol numeric not null check (last_price_sol > 0),
  peak_price_sol numeric not null check (peak_price_sol > 0),
  stop_loss_pct numeric not null default 30 check (stop_loss_pct > 0),
  take_profit_pct numeric not null default 30 check (take_profit_pct > 0),
  trailing_distance_pct numeric not null default 15 check (trailing_distance_pct > 0 and trailing_distance_pct < 100),
  trailing_armed boolean not null default false,
  trailing_stop_price_sol numeric,
  pnl_pct numeric not null default 0,
  net_pnl_pct numeric not null default 0,
  status text not null default 'open' check (status in ('open','closed')),
  exit_reason text check (exit_reason in ('stop_loss','trailing_stop')),
  opened_at timestamptz not null default now(),
  closed_at timestamptz,
  updated_at timestamptz not null default now()
);
create index if not exists smart_money_shadow_positions_open_idx
  on public.sniper_smart_money_shadow_positions(status,opened_at desc) where status='open';
create index if not exists smart_money_shadow_positions_wallet_idx
  on public.sniper_smart_money_shadow_positions(wallet,opened_at desc);
alter table public.sniper_smart_money_shadow_positions enable row level security;
revoke all on public.sniper_smart_money_shadow_positions from public,anon,authenticated;
grant select,insert,update,delete on public.sniper_smart_money_shadow_positions to service_role;
