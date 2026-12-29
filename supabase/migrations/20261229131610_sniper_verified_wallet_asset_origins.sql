set local lock_timeout = '3s';
-- Verified historical wallet provenance; never creates trading positions or market data.
create table if not exists sniper.wallet_asset_origin_evidence (
 wallet_id uuid not null references sniper.wallets(id), mint text not null,
 origin text not null check(origin in ('recovery_buy','external_transfer','external_activity')),
 amount_raw numeric(40,0) not null check(amount_raw>0), decimals integer not null check(decimals between 0 and 18),
 token_account text not null, evidence_signature text not null, head_signature text not null,
 observed_at timestamptz not null, consumed_at timestamptz,
 primary key(wallet_id,mint),
 check(mint ~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'),
 check(token_account ~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'),
 check(evidence_signature ~ '^[1-9A-HJ-NP-Za-km-z]{80,100}$' and head_signature ~ '^[1-9A-HJ-NP-Za-km-z]{80,100}$')
);
alter table sniper.wallet_asset_origin_evidence enable row level security;
revoke all on sniper.wallet_asset_origin_evidence from public,anon,authenticated;
-- Evidence is populated by an independently verified, operator-controlled chain audit.
alter table sniper.wallet_burns alter column position_id drop not null;

CREATE OR REPLACE FUNCTION public.sniper_wallet_asset_origins(p_telegram_id bigint, p_wallet_id uuid, p_mints text[])
 RETURNS jsonb
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO ''
AS $function$
with selected_wallet as (
  select id, telegram_id from sniper.wallets
  where id=p_wallet_id and telegram_id=p_telegram_id
    and status='active' and chain='solana' and custody_mode='managed'
), mints as (
  select distinct m.mint
  from selected_wallet w cross join unnest(p_mints) m(mint)
  where cardinality(p_mints)<=1000 and m.mint ~ '^[1-9A-HJ-NP-Za-km-z]{32,44}$'
), positions as (
  select p.mint, bool_or(p.status in ('open','parked','buy_pending','sell_pending','closing')) as active,
    bool_or(p.status='closed') as closed
  from sniper.positions p join selected_wallet w on p.wallet_id=w.id and p.telegram_id=w.telegram_id
  join mints m on m.mint=p.mint group by p.mint
), receipts as (
  select f.quote_mint mint, sum(f.quote_amount) received
  from sniper.live_order_fills f join selected_wallet w on f.wallet_id=w.id and f.telegram_id=w.telegram_id
  join mints m on m.mint=f.quote_mint where f.side='sell' and f.quote_amount>0 group by f.quote_mint
), conversions as (
  select c.mint, coalesce(sum(c.amount) filter(where c.status='confirmed'),0) used,
    bool_or(c.status='pending') pending
  from sniper.quote_asset_conversions c join selected_wallet w on c.wallet_id=w.id and c.telegram_id=w.telegram_id
  join mints m on m.mint=c.mint group by c.mint
), evidence as (
  select e.* from sniper.wallet_asset_origin_evidence e join selected_wallet w on e.wallet_id=w.id
   join mints m on m.mint=e.mint where e.consumed_at is null
), pending_orders as (
  select distinct o.mint from sniper.live_orders o join selected_wallet w on o.wallet_id=w.id
   join mints m on m.mint=o.mint where (o.status in ('prepared','broadcasting','submitted','unknown')
     or (o.status='confirmed' and not exists(select 1 from sniper.live_order_fills f where f.order_id=o.id)))
), details as (
  select m.mint, coalesce(p.active,false) active, coalesce(p.closed,false) closed,
    coalesce(r.received,0) received, greatest(0,coalesce(r.received,0)-coalesce(c.used,0)) available,
    coalesce(c.pending,false) pending, e.origin evidence_origin,e.amount_raw,e.decimals,e.token_account,e.evidence_signature,e.head_signature,e.observed_at,
    (po.mint is not null) unsettled,
    exists(select 1 from sniper.wallet_burns b join selected_wallet w on w.id=b.wallet_id where b.mint=m.mint and b.status in ('prepared','broadcasting','submitted','unknown')) burn_pending
  from mints m left join positions p using(mint) left join receipts r using(mint) left join conversions c using(mint) left join evidence e using(mint) left join pending_orders po using(mint)
)
select coalesce(jsonb_agg(jsonb_build_object(
  'mint', mint,
  'origin', case
    when active or unsettled then 'active_position'
    when mint='So11111111111111111111111111111111111111112' then 'wrapped_sol'
    when closed and (received>0 or pending) then 'mixed'
    when received>0 or pending then 'sale_receipt'
    when evidence_origin is not null then evidence_origin
    when closed then 'closed_position_residual'
    else 'unverified' end,
  'received',received::text,'available',available::text,'pending',pending,
  'evidenceRaw',amount_raw::text,'evidenceDecimals',decimals,'evidenceAccount',token_account,
  'burnPending',burn_pending,'evidenceSignature',evidence_signature,'evidenceHead',head_signature,'evidenceAt',observed_at
) order by mint),'[]'::jsonb) from details;
$function$
;
revoke all on function public.sniper_wallet_asset_origins(bigint,uuid,text[]) from public,anon,authenticated;
grant execute on function public.sniper_wallet_asset_origins(bigint,uuid,text[]) to service_role;

create or replace function public.sniper_wallet_external_burn_claim(p_request_id uuid,p_telegram_id bigint,p_wallet_id uuid,p_mint text,p_amount_raw numeric,p_decimals integer,p_evidence_head text)
returns jsonb language plpgsql security definer set search_path='' as $$
declare v_row sniper.wallet_burns%rowtype; evidence sniper.wallet_asset_origin_evidence%rowtype; proof jsonb;
begin
 if p_request_id is null or p_wallet_id is null or p_telegram_id is null or p_mint is null or p_evidence_head is null or p_amount_raw is null or p_amount_raw<=0 or p_amount_raw<>trunc(p_amount_raw) or p_decimals is null or p_decimals not between 0 and 18
   or p_mint in ('So11111111111111111111111111111111111111112','EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v') then
   raise exception 'external_burn_invalid';
 end if;
 perform 1 from sniper.wallets where id=p_wallet_id and telegram_id=p_telegram_id and status='active' and custody_mode='managed' and chain='solana' for update;
 if not found then raise exception 'active_managed_wallet_required'; end if;
 perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('sniper-wallet:'||p_wallet_id::text,0));
 perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('sniper-wallet-mint:'||p_wallet_id::text||':'||p_mint,0));
 select * into evidence from sniper.wallet_asset_origin_evidence where wallet_id=p_wallet_id and mint=p_mint for update;
 if not found or evidence.origin<>'external_transfer' or evidence.consumed_at is not null or evidence.amount_raw<>p_amount_raw or evidence.decimals<>p_decimals
   or evidence.head_signature is distinct from p_evidence_head then raise exception 'external_burn_evidence_changed'; end if;
 proof := (public.sniper_wallet_asset_origins(p_telegram_id,p_wallet_id,array[p_mint]))->0;
 if proof->>'origin' is distinct from 'external_transfer' then raise exception 'external_burn_origin_conflict'; end if;
 if exists(select 1 from sniper.wallet_withdrawals w where w.wallet_id=p_wallet_id and w.status in ('prepared','broadcasting','submitted','unknown'))
    or exists(select 1 from sniper.quote_asset_conversions c where c.wallet_id=p_wallet_id and c.mint=p_mint and c.status='pending') then
   raise exception 'pending_wallet_operation';
 end if;
 insert into sniper.wallet_burns(request_id,telegram_id,wallet_id,position_id,mint,amount_raw,decimals,status)
 values(p_request_id,p_telegram_id,p_wallet_id,null,p_mint,p_amount_raw,p_decimals,'prepared')
 on conflict do nothing returning * into v_row;
 if not found then raise exception 'external_burn_already_reserved'; end if;
 return pg_catalog.jsonb_build_object('claimed',true,'request_id',v_row.request_id,'telegram_id',v_row.telegram_id,'wallet_id',v_row.wallet_id,
   'position_id',null,'mint',v_row.mint,'amount_raw',v_row.amount_raw,'decimals',v_row.decimals,'status',v_row.status);
end; $$;
revoke all on function public.sniper_wallet_external_burn_claim(uuid,bigint,uuid,text,numeric,integer,text) from public,anon,authenticated;
grant execute on function public.sniper_wallet_external_burn_claim(uuid,bigint,uuid,text,numeric,integer,text) to service_role;

CREATE OR REPLACE FUNCTION public.sniper_wallet_burn_finalize(p_request_id uuid, p_signature text)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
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

    if v_row.position_id is null then
        update sniper.wallet_asset_origin_evidence set consumed_at=pg_catalog.now()
         where wallet_id=v_row.wallet_id and mint=v_row.mint and origin='external_transfer'
           and amount_raw=v_row.amount_raw and decimals=v_row.decimals and consumed_at is null;
        if not found then raise exception 'external_burn_evidence_changed'; end if;
        update sniper.wallet_burns set status='confirmed',signature=p_signature,error_code=null,
          confirmed_at=coalesce(confirmed_at,pg_catalog.now()),updated_at=pg_catalog.now()
         where request_id=p_request_id returning * into v_row;
        return pg_catalog.jsonb_build_object('request_id',v_row.request_id,'position_id',null,
          'status',v_row.status,'signature',v_row.signature,'amount_raw',v_row.amount_raw,'decimals',v_row.decimals);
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

    v_expected_raw := v_position.quantity * power(10::numeric, v_row.decimals);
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
$function$
;
revoke all on function public.sniper_wallet_burn_finalize(uuid,text) from public,anon,authenticated;
grant execute on function public.sniper_wallet_burn_finalize(uuid,text) to service_role;

