-- Manual parked transfers are distinct from sales. Do not mutate existing records.
alter table sniper.wallet_withdrawals
  add column if not exists parked_position_id uuid,
  add column if not exists parked_token_decimals integer;

create or replace function public.sniper_wallet_parked_transfer_claim(
  p_request_id uuid, p_telegram_id bigint, p_wallet_id uuid, p_mint text,
  p_destination text, p_amount_raw numeric, p_position_id uuid, p_decimals integer
) returns jsonb
language plpgsql security definer set search_path to ''
as $$
declare
  v_claim jsonb;
  v_position sniper.positions%rowtype;
begin
  if p_position_id is null or p_decimals is null or p_decimals not between 0 and 18
    or p_amount_raw is null or p_amount_raw <= 0 or p_amount_raw <> trunc(p_amount_raw) then
    raise exception 'parked_transfer_invalid';
  end if;
  -- Existing withdrawal and rent/burn triggers take the wallet lock.
  v_claim := public.sniper_wallet_withdrawal_claim(
      p_request_id,p_telegram_id,p_wallet_id,'token',p_mint,p_destination,p_amount_raw);
  if coalesce((v_claim->>'claimed')::boolean,false) is not true then
    return v_claim;
  end if;
  perform pg_advisory_xact_lock(hashtextextended('sniper-wallet-mint:'||p_wallet_id::text||':'||p_mint,0));
  select p.* into v_position from sniper.positions p
    where p.id=p_position_id and p.telegram_id=p_telegram_id and p.wallet_id=p_wallet_id
      and p.mint=p_mint and p.status='parked' and p.quantity>0 for update;
  if not found or v_position.quantity*power(10::numeric,p_decimals)<>p_amount_raw then
    raise exception 'parked_transfer_quantity_changed';
  end if;
  if exists(select 1 from sniper.positions p where p.wallet_id=p_wallet_id and p.mint=p_mint
       and p.id<>p_position_id and p.status in ('open','parked') and p.quantity>0)
     or exists(select 1 from sniper.live_orders o where o.wallet_id=p_wallet_id
       and o.status in ('prepared','broadcasting','submitted','unknown')) then
    raise exception 'parked_transfer_conflicting_position_or_order';
  end if;
  update sniper.wallet_withdrawals w
    set parked_position_id=p_position_id,parked_token_decimals=p_decimals
    where w.request_id=p_request_id and w.status='prepared';
  if not found then raise exception 'parked_transfer_claim_missing'; end if;
  return v_claim;
end;
$$;
revoke all on function public.sniper_wallet_parked_transfer_claim(uuid,bigint,uuid,text,text,numeric,uuid,integer) from public,anon,authenticated;
grant execute on function public.sniper_wallet_parked_transfer_claim(uuid,bigint,uuid,text,text,numeric,uuid,integer) to service_role;

-- A confirmed chain transfer closes just the original ledger position.
-- It is not a sell: no proceeds or P/L are invented. Existing accounting fields stay intact.
create or replace function sniper.finalize_parked_transfer_on_confirmation()
returns trigger language plpgsql security definer set search_path to ''
as $$
begin
  if new.parked_position_id is null or new.status<>'confirmed' or old.status='confirmed' then
    return new;
  end if;
  if old.status not in ('broadcasting','submitted','unknown') or new.kind<>'token'
    or new.parked_token_decimals is null or old.signature is null
    or new.signature is distinct from old.signature
    or new.signature !~ '^[1-9A-HJ-NP-Za-km-z]{80,100}$' then
    raise exception 'parked_transfer_finalization_invalid';
  end if;
  update sniper.positions p
    set quantity=0,status='closed',closed_at=coalesce(p.closed_at,now()),
        parked_reason='manual_token_transfer_confirmed',updated_at=now()
    where p.id=new.parked_position_id and p.wallet_id=new.wallet_id
      and p.telegram_id=new.telegram_id and p.mint=new.mint and p.status='parked'
      and p.quantity*power(10::numeric,new.parked_token_decimals)=new.amount_raw;
  if not found then raise exception 'parked_transfer_position_changed_before_finalize'; end if;
  return new;
end;
$$;
revoke all on function sniper.finalize_parked_transfer_on_confirmation() from public,anon,authenticated;
drop trigger if exists sniper_finalize_parked_transfer on sniper.wallet_withdrawals;
create trigger sniper_finalize_parked_transfer before update of status on sniper.wallet_withdrawals
  for each row execute function sniper.finalize_parked_transfer_on_confirmation();

-- Extend the existing wallet/mint lock, not the trading strategy.
create or replace function public.sniper_block_orders_during_parked_burn()
returns trigger language plpgsql security definer set search_path to ''
as $$
begin
    perform pg_advisory_xact_lock(hashtextextended('sniper-wallet:' || new.wallet_id::text, 0));
    perform pg_advisory_xact_lock(hashtextextended('sniper-wallet-mint:' || new.wallet_id::text || ':' || new.mint, 0));
    if exists (
        select 1 from sniper.wallet_burns b
         where b.wallet_id = new.wallet_id and b.mint = new.mint
           and b.status in ('prepared','broadcasting','submitted','unknown')
    ) then
        raise exception 'parked_burn_in_progress_for_mint';
    end if;
    if exists (
        select 1 from sniper.wallet_withdrawals w
         where w.wallet_id=new.wallet_id and w.mint=new.mint and w.parked_position_id is not null
           and w.status in ('prepared','broadcasting','submitted','unknown')
    ) then
        raise exception 'parked_transfer_in_progress_for_mint';
    end if;
    return new;
end;
$$;
