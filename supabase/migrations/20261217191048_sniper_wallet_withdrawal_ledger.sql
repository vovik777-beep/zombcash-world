create table if not exists sniper.wallet_withdrawals (
  id uuid primary key default gen_random_uuid(),
  request_id uuid not null unique,
  telegram_id bigint not null,
  wallet_id uuid not null references sniper.wallets(id) on delete restrict,
  kind text not null check (kind in ('sol','token')),
  mint text,
  destination text not null,
  amount_raw numeric(30,0) not null check (amount_raw > 0),
  status text not null default 'prepared'
    check (status in ('prepared','broadcasting','submitted','confirmed','failed','unknown')),
  signature text,
  error_code text,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  confirmed_at timestamptz,
  constraint wallet_withdrawals_kind_mint_check check (
    (kind='sol' and mint is null) or (kind='token' and mint is not null)
  )
);
create unique index if not exists wallet_withdrawals_one_active_per_wallet
  on sniper.wallet_withdrawals(wallet_id)
  where status in ('prepared','broadcasting','submitted','unknown');
create unique index if not exists wallet_withdrawals_signature_unique
  on sniper.wallet_withdrawals(signature) where signature is not null;
create index if not exists wallet_withdrawals_owner_created
  on sniper.wallet_withdrawals(telegram_id, created_at desc);

alter table sniper.wallet_withdrawals enable row level security;
revoke all on sniper.wallet_withdrawals from public, anon, authenticated;
grant select, insert, update on sniper.wallet_withdrawals to service_role;

create or replace function public.sniper_wallet_withdrawal_claim(
  p_request_id uuid, p_telegram_id bigint, p_wallet_id uuid, p_kind text,
  p_mint text, p_destination text, p_amount_raw numeric
) returns jsonb
language plpgsql security definer set search_path = ''
as $function$
declare v_row sniper.wallet_withdrawals%rowtype;
begin
  if p_kind not in ('sol','token') or p_amount_raw is null or p_amount_raw <= 0
     or p_destination is null or length(p_destination) < 32 then
    raise exception 'invalid_withdrawal_request';
  end if;
  if (p_kind='sol' and p_mint is not null) or (p_kind='token' and p_mint is null) then
    raise exception 'invalid_withdrawal_asset';
  end if;
  if not exists (
    select 1 from sniper.wallets w
     where w.id=p_wallet_id and w.telegram_id=p_telegram_id
       and w.status='active' and w.custody_mode='managed'
  ) then raise exception 'managed_wallet_owner_mismatch'; end if;

  insert into sniper.wallet_withdrawals
    (request_id,telegram_id,wallet_id,kind,mint,destination,amount_raw,status)
  values (p_request_id,p_telegram_id,p_wallet_id,p_kind,p_mint,p_destination,p_amount_raw,'prepared')
  on conflict do nothing;

  select * into v_row from sniper.wallet_withdrawals where request_id=p_request_id;
  if not found then
    select * into v_row from sniper.wallet_withdrawals
     where wallet_id=p_wallet_id and status in ('prepared','broadcasting','submitted','unknown')
     order by created_at desc limit 1;
  end if;
  if not found then raise exception 'withdrawal_claim_unavailable'; end if;

  return jsonb_build_object(
    'request_id',v_row.request_id,'telegram_id',v_row.telegram_id,'wallet_id',v_row.wallet_id,
    'kind',v_row.kind,'mint',v_row.mint,'destination',v_row.destination,
    'amount_raw',v_row.amount_raw::text,'status',v_row.status,
    'signature',v_row.signature,'error_code',v_row.error_code
  );
end;
$function$;

create or replace function public.sniper_wallet_withdrawal_update(
  p_request_id uuid, p_status text, p_signature text default null, p_error_code text default null
) returns jsonb
language plpgsql security definer set search_path = ''
as $function$
declare v_row sniper.wallet_withdrawals%rowtype;
begin
  if p_status not in ('broadcasting','submitted','confirmed','failed','unknown') then
    raise exception 'invalid_withdrawal_status';
  end if;
  update sniper.wallet_withdrawals
     set status=p_status, signature=coalesce(p_signature,signature),
         error_code=case when p_status in ('failed','unknown') then left(p_error_code,120) else null end,
         updated_at=now(),
         confirmed_at=case when p_status='confirmed' then now() else confirmed_at end
   where request_id=p_request_id returning * into v_row;
  if not found then raise exception 'withdrawal_not_found'; end if;
  return jsonb_build_object('request_id',v_row.request_id,'status',v_row.status,
    'signature',v_row.signature,'error_code',v_row.error_code);
end;
$function$;

revoke all on function public.sniper_wallet_withdrawal_claim(uuid,bigint,uuid,text,text,text,numeric) from public, anon, authenticated;
revoke all on function public.sniper_wallet_withdrawal_update(uuid,text,text,text) from public, anon, authenticated;
grant execute on function public.sniper_wallet_withdrawal_claim(uuid,bigint,uuid,text,text,text,numeric) to service_role;
grant execute on function public.sniper_wallet_withdrawal_update(uuid,text,text,text) to service_role;
