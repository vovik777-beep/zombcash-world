-- Resumable, idempotent wallet history reconciliation progress.
alter table sniper.wallet_reconciliation_state
  add column if not exists scan_cursor text,
  add column if not exists scan_target_slot bigint,
  add column if not exists scan_target_balance_lamports bigint,
  add column if not exists scanned_delta_lamports bigint not null default 0,
  add column if not exists scanned_transaction_count bigint not null default 0,
  add column if not exists history_boundary_reached boolean not null default false;

create table if not exists sniper.wallet_reconciliation_signatures (
  wallet_id uuid not null references sniper.wallets(id) on delete cascade,
  signature text not null,
  slot bigint not null check (slot >= 0),
  delta_lamports bigint not null,
  fee_lamports bigint not null check (fee_lamports >= 0),
  failed boolean not null default false,
  created_at timestamptz not null default now(),
  primary key (wallet_id, signature)
);

alter table sniper.wallet_reconciliation_signatures enable row level security;
revoke all on table sniper.wallet_reconciliation_signatures from public, anon, authenticated;
grant select, insert on table sniper.wallet_reconciliation_signatures to service_role;
grant update on table sniper.wallet_reconciliation_state to service_role;

create or replace function public.sniper_wallet_reconciliation_save_page(
  p_telegram_id bigint,
  p_wallet_id uuid,
  p_expected_cursor text,
  p_next_cursor text,
  p_target_slot bigint,
  p_target_balance_lamports bigint,
  p_entries jsonb,
  p_boundary_reached boolean,
  p_last_scanned_slot bigint
)
returns jsonb
language plpgsql
security definer
set search_path = ''
as $$
declare
  v_state sniper.wallet_reconciliation_state%rowtype;
  v_inserted bigint := 0;
  v_total_count bigint := 0;
  v_total_delta bigint := 0;
begin
  if p_telegram_id is null or p_telegram_id <= 0 or p_wallet_id is null
     or p_target_slot is null or p_target_slot < 0
     or p_target_balance_lamports is null or p_target_balance_lamports < 0
     or p_entries is null or jsonb_typeof(p_entries) <> 'array'
     or jsonb_array_length(p_entries) > 1000
     or p_boundary_reached is null then
    raise exception 'invalid_reconciliation_page';
  end if;

  if not exists (
    select 1 from sniper.wallets w
    where w.id = p_wallet_id and w.telegram_id = p_telegram_id
      and w.chain = 'solana' and w.status = 'active'
  ) then
    raise exception 'wallet_owner_mismatch';
  end if;

  select * into v_state
  from sniper.wallet_reconciliation_state
  where wallet_id = p_wallet_id and telegram_id = p_telegram_id
  for update;

  if not found then raise exception 'wallet_baseline_state_unavailable'; end if;
  if v_state.coverage_status = 'history_complete' then
    raise exception 'reconciliation_already_complete';
  end if;
  if v_state.scan_cursor is distinct from p_expected_cursor then
    return jsonb_build_object('saved', false, 'reason', 'cursor_conflict',
      'currentCursor', v_state.scan_cursor, 'status', v_state.coverage_status);
  end if;
  if v_state.scan_target_slot is not null and (v_state.scan_target_slot <> p_target_slot
     or v_state.scan_target_balance_lamports <> p_target_balance_lamports) then
    raise exception 'reconciliation_target_changed';
  end if;
  if p_target_slot < v_state.baseline_slot then raise exception 'reconciliation_target_before_baseline'; end if;

  if exists (
    select 1
    from jsonb_to_recordset(p_entries) as e(signature text, slot bigint, delta_lamports bigint, fee_lamports bigint, failed boolean)
    where e.signature is null or length(e.signature) = 0 or e.slot is null
       or e.slot <= v_state.baseline_slot or e.slot > p_target_slot
       or e.delta_lamports is null or e.fee_lamports is null or e.fee_lamports < 0
       or e.failed is null
  ) then
    raise exception 'invalid_reconciliation_entry';
  end if;

  insert into sniper.wallet_reconciliation_signatures (
    wallet_id, signature, slot, delta_lamports, fee_lamports, failed
  )
  select p_wallet_id, e.signature, e.slot, e.delta_lamports, e.fee_lamports, e.failed
  from jsonb_to_recordset(p_entries) as e(
    signature text, slot bigint, delta_lamports bigint, fee_lamports bigint, failed boolean
  )
  on conflict (wallet_id, signature) do nothing;
  get diagnostics v_inserted = row_count;

  select count(*), coalesce(sum(delta_lamports), 0)
    into v_total_count, v_total_delta
  from sniper.wallet_reconciliation_signatures
  where wallet_id = p_wallet_id;

  update sniper.wallet_reconciliation_state
  set coverage_status = 'scanning',
      scan_cursor = p_next_cursor,
      scan_target_slot = p_target_slot,
      scan_target_balance_lamports = p_target_balance_lamports,
      scanned_delta_lamports = v_total_delta,
      scanned_transaction_count = v_total_count,
      history_boundary_reached = history_boundary_reached or p_boundary_reached,
      last_scanned_slot = greatest(coalesce(last_scanned_slot, baseline_slot),
                                   coalesce(p_last_scanned_slot, baseline_slot)),
      updated_at = now()
  where wallet_id = p_wallet_id and telegram_id = p_telegram_id
  returning * into v_state;

  return jsonb_build_object(
    'saved', true, 'inserted', v_inserted,
    'transactionCount', v_state.scanned_transaction_count,
    'deltaLamports', v_state.scanned_delta_lamports,
    'cursor', v_state.scan_cursor,
    'boundaryReached', v_state.history_boundary_reached,
    'status', v_state.coverage_status
  );
end;
$$;

create or replace function public.sniper_wallet_reconciliation_finalize(
  p_telegram_id bigint,
  p_wallet_id uuid,
  p_observed_balance_lamports bigint,
  p_target_slot bigint
)
returns jsonb
language plpgsql
security definer
set search_path = ''
as $$
declare
  v_state sniper.wallet_reconciliation_state%rowtype;
  v_calculated bigint;
  v_discrepancy bigint;
begin
  if p_telegram_id is null or p_telegram_id <= 0 or p_wallet_id is null
     or p_observed_balance_lamports is null or p_observed_balance_lamports < 0
     or p_target_slot is null or p_target_slot < 0 then
    raise exception 'invalid_reconciliation_finalize';
  end if;

  if not exists (
    select 1 from sniper.wallets w
    where w.id = p_wallet_id and w.telegram_id = p_telegram_id
      and w.chain = 'solana' and w.status = 'active'
  ) then
    raise exception 'wallet_owner_mismatch';
  end if;

  select * into v_state
  from sniper.wallet_reconciliation_state
  where wallet_id = p_wallet_id and telegram_id = p_telegram_id
  for update;

  if not found then raise exception 'wallet_baseline_state_unavailable'; end if;
  if v_state.history_boundary_reached is not true
     or v_state.scan_target_slot is distinct from p_target_slot
     or v_state.scan_target_balance_lamports is distinct from p_observed_balance_lamports then
    raise exception 'reconciliation_history_incomplete_or_snapshot_mismatch';
  end if;

  v_calculated := v_state.baseline_lamports + v_state.scanned_delta_lamports;
  v_discrepancy := p_observed_balance_lamports - v_calculated;

  update sniper.wallet_reconciliation_state
  set coverage_status = case when v_discrepancy = 0 then 'history_complete' else 'discrepancy' end,
      reconciled_balance_lamports = p_observed_balance_lamports,
      discrepancy_lamports = v_discrepancy,
      updated_at = now()
  where wallet_id = p_wallet_id and telegram_id = p_telegram_id;

  return jsonb_build_object(
    'status', case when v_discrepancy = 0 then 'history_complete' else 'discrepancy' end,
    'calculatedBalanceLamports', v_calculated,
    'observedBalanceLamports', p_observed_balance_lamports,
    'discrepancyLamports', v_discrepancy,
    'transactionCount', v_state.scanned_transaction_count
  );
end;
$$;

revoke all on function public.sniper_wallet_reconciliation_save_page(bigint, uuid, text, text, bigint, bigint, jsonb, boolean, bigint)
  from public, anon, authenticated;
revoke all on function public.sniper_wallet_reconciliation_finalize(bigint, uuid, bigint, bigint)
  from public, anon, authenticated;
grant execute on function public.sniper_wallet_reconciliation_save_page(bigint, uuid, text, text, bigint, bigint, jsonb, boolean, bigint)
  to service_role;
grant execute on function public.sniper_wallet_reconciliation_finalize(bigint, uuid, bigint, bigint)
  to service_role;
