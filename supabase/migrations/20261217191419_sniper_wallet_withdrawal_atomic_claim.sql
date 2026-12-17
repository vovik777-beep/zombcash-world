create or replace function public.sniper_wallet_withdrawal_claim(
  p_request_id uuid, p_telegram_id bigint, p_wallet_id uuid, p_kind text,
  p_mint text, p_destination text, p_amount_raw numeric
) returns jsonb
language plpgsql security definer set search_path = ''
as $function$
declare
  v_row sniper.wallet_withdrawals%rowtype;
  v_claimed boolean := false;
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
  on conflict do nothing returning * into v_row;

  if found then
    v_claimed := true;
  else
    select * into v_row from sniper.wallet_withdrawals where request_id=p_request_id;
    if not found then
      select * into v_row from sniper.wallet_withdrawals
       where wallet_id=p_wallet_id and status in ('prepared','broadcasting','submitted','unknown')
       order by created_at desc limit 1;
    end if;
  end if;
  if not found and not v_claimed then raise exception 'withdrawal_claim_unavailable'; end if;

  return jsonb_build_object(
    'claimed',v_claimed,'request_id',v_row.request_id,'telegram_id',v_row.telegram_id,
    'wallet_id',v_row.wallet_id,'kind',v_row.kind,'mint',v_row.mint,
    'destination',v_row.destination,'amount_raw',v_row.amount_raw::text,
    'status',v_row.status,'signature',v_row.signature,'error_code',v_row.error_code
  );
end;
$function$;
revoke all on function public.sniper_wallet_withdrawal_claim(uuid,bigint,uuid,text,text,text,numeric) from public, anon, authenticated;
grant execute on function public.sniper_wallet_withdrawal_claim(uuid,bigint,uuid,text,text,text,numeric) to service_role;
