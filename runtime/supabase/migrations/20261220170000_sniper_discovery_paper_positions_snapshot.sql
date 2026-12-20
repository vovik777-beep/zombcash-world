create or replace function public.sniper_discovery_paper_positions_snapshot()
returns table (
  telegram_id bigint,
  enabled boolean,
  buy_amount_sol numeric,
  take_profit_pct numeric,
  stop_loss_pct numeric,
  max_open_positions integer,
  paper_fee_bps integer,
  paper_network_fee_sol numeric,
  open_positions jsonb
)
language sql
security definer
set search_path = public, sniper, pg_temp
stable
as $$
  select
    d.telegram_id,
    d.enabled,
    least(greatest(d.max_lot_sol,0.0001),0.002),
    d.take_profit_pct,
    d.stop_loss_pct,
    6::integer,
    100::integer,
    0.00005::numeric,
    coalesce((
      select jsonb_agg(to_jsonb(p) order by p.opened_at asc)
      from public.sniper_discovery_paper_positions p
      where p.telegram_id=d.telegram_id and p.status='open'
    ), '[]'::jsonb)
  from sniper.dex_live_settings d
  where d.enabled is true
$$;

revoke all on function public.sniper_discovery_paper_positions_snapshot() from public, anon, authenticated;
grant execute on function public.sniper_discovery_paper_positions_snapshot() to service_role;
