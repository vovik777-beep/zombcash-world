-- Safe, user-initiated burn for a parked managed-wallet position.
-- A burn is allowed only after the API has confirmed that no safe sell chunk exists.
-- The database lock serializes burns against live orders and wallet withdrawals.

create table if not exists sniper.wallet_burns (
    id uuid primary key default gen_random_uuid(),
    request_id uuid not null unique,
    telegram_id bigint not null,
    wallet_id uuid not null references sniper.wallets(id) on delete restrict,
    position_id uuid not null references sniper.positions(id) on delete restrict,
    mint text not null,
    amount_raw numeric(30,0) not null check (amount_raw > 0),
    decimals integer not null check (decimals between 0 and 18),
    status text not null default 'prepared'
        check (status in ('prepared','broadcasting','submitted','unknown','confirmed','failed')),
    signature text,
    error_code text,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    confirmed_at timestamptz
);

create index if not exists wallet_burns_telegram_created_idx
    on sniper.wallet_burns (telegram_id, created_at desc);

create unique index if not exists wallet_burns_one_active_mint_idx
    on sniper.wallet_burns (wallet_id, mint)
    where status in ('prepared','broadcasting','submitted','unknown');

alter table sniper.wallet_burns enable row level security;
revoke all on sniper.wallet_burns from anon, authenticated;
grant select, insert, update on sniper.wallet_burns to service_role;

create or replace function public.sniper_wallet_burn_claim(
    p_request_id uuid,
    p_telegram_id bigint,
    p_wallet_id uuid,
    p_position_id uuid,
    p_mint text,
    p_amount_raw numeric,
    p_decimals integer
) returns jsonb
language plpgsql
security definer
set search_path = ''
as $$
declare
    v_position record;
    v_row record;
    v_claimed boolean := false;
begin
    if p_request_id is null or p_telegram_id is null or p_wallet_id is null
       or p_position_id is null or p_mint is null or p_mint !~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'
       or p_amount_raw is null or p_amount_raw <= 0
       or p_decimals is null or p_decimals < 0 or p_decimals > 18 then
        raise exception 'parked_burn_claim_invalid';
    end if;

    -- Serialize this claim with live-order inserts and wallet withdrawals.
    -- All three paths acquire wallet first, then wallet+mint, avoiding races
    -- where both sides pass their existence checks before either commits.
    perform pg_advisory_xact_lock(
        hashtextextended('sniper-wallet:' || p_wallet_id::text, 0)
    );
    perform pg_advisory_xact_lock(
        hashtextextended('sniper-wallet-mint:' || p_wallet_id::text || ':' || p_mint, 0)
    );

    select p.* into v_position
      from sniper.positions p
     where p.id = p_position_id
       and p.telegram_id = p_telegram_id
       and p.wallet_id = p_wallet_id
       and p.mint = p_mint
       and p.status = 'parked'
       and p.quantity > 0
     for update;

    if not found then
        raise exception 'parked_position_not_current';
    end if;

    if p_amount_raw <> trunc(v_position.quantity * power(10::numeric, p_decimals)) then
        raise exception 'parked_burn_must_equal_tracked_quantity';
    end if;

    if exists (
        select 1 from sniper.positions p
         where p.telegram_id = p_telegram_id
           and p.wallet_id = p_wallet_id
           and p.mint = p_mint
           and p.id <> p_position_id
           and p.status = 'open'
           and p.quantity > 0
    ) then
        raise exception 'open_position_for_mint_exists';
    end if;

    if exists (
        select 1
          from sniper.live_orders o
         where o.wallet_id = p_wallet_id
           and o.mint = p_mint
           and o.status in ('prepared','broadcasting','submitted','unknown')
    ) then
        raise exception 'pending_live_order_reconciliation_required';
    end if;

    if exists (
        select 1
          from sniper.wallet_withdrawals w
         where w.wallet_id = p_wallet_id
           and w.status in ('prepared','broadcasting','submitted','unknown')
    ) then
        raise exception 'pending_wallet_withdrawal_reconciliation_required';
    end if;

    insert into sniper.wallet_burns (
        request_id, telegram_id, wallet_id, position_id, mint, amount_raw, decimals, status
    ) values (
        p_request_id, p_telegram_id, p_wallet_id, p_position_id, p_mint, p_amount_raw, p_decimals, 'prepared'
    )
    on conflict do nothing
    returning * into v_row;

    if found then
        v_claimed := true;
    else
        select * into v_row
          from sniper.wallet_burns
         where request_id = p_request_id;

        if not found then
            select * into v_row
              from sniper.wallet_burns
             where wallet_id = p_wallet_id
               and mint = p_mint
               and status in ('prepared','broadcasting','submitted','unknown')
             order by created_at desc
             limit 1;
        end if;
    end if;

    if v_row.id is null then
        raise exception 'parked_burn_claim_conflict';
    end if;

    return jsonb_build_object(
        'claimed', v_claimed,
        'request_id', v_row.request_id,
        'telegram_id', v_row.telegram_id,
        'wallet_id', v_row.wallet_id,
        'position_id', v_row.position_id,
        'mint', v_row.mint,
        'amount_raw', v_row.amount_raw,
        'decimals', v_row.decimals,
        'status', v_row.status,
        'signature', v_row.signature
    );
end;
$$;

create or replace function public.sniper_wallet_burn_update(
    p_request_id uuid,
    p_status text,
    p_signature text default null,
    p_error_code text default null
) returns jsonb
language plpgsql
security definer
set search_path = ''
as $$
declare
    v_row record;
begin
    if p_status not in ('broadcasting','submitted','unknown','failed') then
        raise exception 'parked_burn_status_invalid';
    end if;

    update sniper.wallet_burns
       set status = p_status,
           signature = coalesce(p_signature, signature),
           error_code = p_error_code,
           updated_at = now()
     where request_id = p_request_id
       and status not in ('confirmed','failed')
    returning * into v_row;

    if not found then
        select * into v_row from sniper.wallet_burns where request_id = p_request_id;
    end if;

    if v_row.id is null then
        raise exception 'parked_burn_not_found';
    end if;

    return jsonb_build_object(
        'request_id', v_row.request_id,
        'status', v_row.status,
        'signature', v_row.signature,
        'error_code', v_row.error_code
    );
end;
$$;

create or replace function public.sniper_wallet_burn_finalize(
    p_request_id uuid,
    p_signature text
) returns jsonb
language plpgsql
security definer
set search_path = ''
as $$
declare
    v_row record;
    v_position record;
    v_expected_raw numeric;
begin
    if p_request_id is null or p_signature is null or p_signature !~ '^[1-9A-HJ-NP-Za-km-z]{80,100}$' then
        raise exception 'parked_burn_finalize_arguments_invalid';
    end if;

    select * into v_row
      from sniper.wallet_burns
     where request_id = p_request_id
     for update;

    if not found then
        raise exception 'parked_burn_not_found';
    end if;

    if v_row.status = 'confirmed' then
        if v_row.signature <> p_signature then
            raise exception 'parked_burn_signature_mismatch';
        end if;
        return jsonb_build_object(
            'request_id', v_row.request_id,
            'position_id', v_row.position_id,
            'status', v_row.status,
            'signature', v_row.signature,
            'amount_raw', v_row.amount_raw,
            'decimals', v_row.decimals
        );
    end if;

    if v_row.status not in ('broadcasting','submitted','unknown') then
        raise exception 'parked_burn_not_in_finalizable_state';
    end if;

    if v_row.signature is not null and v_row.signature <> p_signature then
        raise exception 'parked_burn_signature_mismatch';
    end if;

    select * into v_position
      from sniper.positions p
     where p.id = v_row.position_id
       and p.telegram_id = v_row.telegram_id
       and p.wallet_id = v_row.wallet_id
       and p.mint = v_row.mint
     for update;

    if not found then
        raise exception 'parked_position_changed_before_burn_finalize';
    end if;

    if v_position.status <> 'parked' or v_position.quantity <= 0 then
        raise exception 'parked_position_changed_before_burn_finalize';
    end if;

    v_expected_raw := trunc(v_position.quantity * power(10::numeric, v_row.decimals));
    if v_expected_raw <> v_row.amount_raw then
        raise exception 'parked_position_quantity_changed_before_burn_finalize';
    end if;

    update sniper.positions
       set quantity = 0,
           status = 'closed'
     where id = v_row.position_id
       and telegram_id = v_row.telegram_id
       and wallet_id = v_row.wallet_id
       and mint = v_row.mint
       and status = 'parked'
       and quantity = v_position.quantity;

    if not found then
        raise exception 'parked_position_finalize_update_failed';
    end if;

    update sniper.wallet_burns
       set status = 'confirmed',
           signature = p_signature,
           error_code = null,
           confirmed_at = coalesce(confirmed_at, now()),
           updated_at = now()
     where request_id = p_request_id
    returning * into v_row;

    return jsonb_build_object(
        'request_id', v_row.request_id,
        'position_id', v_row.position_id,
        'status', v_row.status,
        'signature', v_row.signature,
        'amount_raw', v_row.amount_raw,
        'decimals', v_row.decimals
    );
end;
$$;

create or replace function public.sniper_wallet_burn_status(
    p_telegram_id bigint
) returns jsonb
language sql
security definer
set search_path = ''
as $$
    select coalesce(
        jsonb_agg(jsonb_build_object(
            'request_id', b.request_id,
            'position_id', b.position_id,
            'wallet_id', b.wallet_id,
            'mint', b.mint,
            'amount_raw', b.amount_raw,
            'decimals', b.decimals,
            'status', b.status,
            'signature', b.signature,
            'error_code', b.error_code,
            'created_at', b.created_at
        ) order by b.created_at desc),
        '[]'::jsonb
    )
    from sniper.wallet_burns b
    where b.telegram_id = p_telegram_id
      and b.status in ('prepared','broadcasting','submitted','unknown');
$$;

create or replace function public.sniper_block_orders_during_parked_burn()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
begin
    -- Match the lock order used by sniper_wallet_burn_claim.
    perform pg_advisory_xact_lock(
        hashtextextended('sniper-wallet:' || new.wallet_id::text, 0)
    );
    perform pg_advisory_xact_lock(
        hashtextextended('sniper-wallet-mint:' || new.wallet_id::text || ':' || new.mint, 0)
    );

    if exists (
        select 1 from sniper.wallet_burns b
         where b.wallet_id = new.wallet_id
           and b.mint = new.mint
           and b.status in ('prepared','broadcasting','submitted','unknown')
    ) then
        raise exception 'parked_burn_in_progress_for_mint';
    end if;
    return new;
end;
$$;

drop trigger if exists sniper_block_orders_during_parked_burn on sniper.live_orders;
create trigger sniper_block_orders_during_parked_burn
before insert or update of wallet_id, mint, status on sniper.live_orders
for each row execute function public.sniper_block_orders_during_parked_burn();

create or replace function public.sniper_block_withdrawals_during_parked_burn()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
begin
    -- Wallet-level lock serializes withdrawals against every parked burn.
    perform pg_advisory_xact_lock(
        hashtextextended('sniper-wallet:' || new.wallet_id::text, 0)
    );

    if exists (
        select 1 from sniper.wallet_burns b
         where b.wallet_id = new.wallet_id
           and b.status in ('prepared','broadcasting','submitted','unknown')
    ) then
        raise exception 'parked_burn_in_progress_for_wallet';
    end if;
    return new;
end;
$$;

drop trigger if exists sniper_block_withdrawals_during_parked_burn on sniper.wallet_withdrawals;
create trigger sniper_block_withdrawals_during_parked_burn
before insert or update of wallet_id, status on sniper.wallet_withdrawals
for each row execute function public.sniper_block_withdrawals_during_parked_burn();

revoke all on function public.sniper_wallet_burn_claim(uuid,bigint,uuid,uuid,text,numeric,integer) from public, anon, authenticated;
revoke all on function public.sniper_wallet_burn_update(uuid,text,text,text) from public, anon, authenticated;
revoke all on function public.sniper_wallet_burn_finalize(uuid,text) from public, anon, authenticated;
revoke all on function public.sniper_wallet_burn_status(bigint) from public, anon, authenticated;
grant execute on function public.sniper_wallet_burn_claim(uuid,bigint,uuid,uuid,text,numeric,integer) to service_role;
grant execute on function public.sniper_wallet_burn_update(uuid,text,text,text) to service_role;
grant execute on function public.sniper_wallet_burn_finalize(uuid,text) to service_role;
grant execute on function public.sniper_wallet_burn_status(bigint) to service_role;
