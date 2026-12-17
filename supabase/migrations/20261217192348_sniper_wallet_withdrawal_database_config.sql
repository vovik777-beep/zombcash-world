create table if not exists sniper.wallet_withdrawal_config (
  config_key boolean primary key default true check (config_key = true),
  source_wallet text not null,
  destination text not null,
  sol_reserve_lamports bigint not null default 10000000 check (sol_reserve_lamports between 5000000 and 1000000000),
  enabled boolean not null default true,
  updated_at timestamptz not null default now(),
  constraint wallet_withdrawal_source_format check (source_wallet ~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'),
  constraint wallet_withdrawal_destination_format check (destination ~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'),
  constraint wallet_withdrawal_source_destination_different check (source_wallet <> destination)
);
alter table sniper.wallet_withdrawal_config enable row level security;
revoke all on sniper.wallet_withdrawal_config from public, anon, authenticated;
grant select, insert, update on sniper.wallet_withdrawal_config to service_role;
insert into sniper.wallet_withdrawal_config (config_key,source_wallet,destination,sol_reserve_lamports,enabled,updated_at)
values (true,'2W8h4sKW7CXc3E3ErfQmjMJD2G8Jxzfe9ZmtXqqQgDuA','6jsHhJk2vFGmRW5L12UQqBK9zgjewH8KRtqB7rogwX7u',10000000,true,now())
on conflict (config_key) do update set source_wallet=excluded.source_wallet,destination=excluded.destination,sol_reserve_lamports=excluded.sol_reserve_lamports,enabled=excluded.enabled,updated_at=now();
create or replace function public.sniper_wallet_withdrawal_config_get(p_telegram_id bigint)
returns jsonb language sql stable security definer set search_path = ''
as $function$
  select coalesce((select pg_catalog.jsonb_build_object('enabled',c.enabled,'source_wallet',c.source_wallet,'destination',c.destination,'sol_reserve_lamports',c.sol_reserve_lamports)
    from sniper.wallet_withdrawal_config c join sniper.wallets w on w.public_key=c.source_wallet and w.telegram_id=p_telegram_id and w.status='active' and w.custody_mode='managed'
    where c.config_key=true limit 1),pg_catalog.jsonb_build_object('enabled',false));
$function$;
revoke all on function public.sniper_wallet_withdrawal_config_get(bigint) from public, anon, authenticated;
grant execute on function public.sniper_wallet_withdrawal_config_get(bigint) to service_role;
