create or replace function public.sniper_discovery_paper_snapshot()
returns table (
  telegram_id bigint,
  enabled boolean,
  buy_amount_sol numeric,
  take_profit_pct numeric,
  stop_loss_pct numeric,
  max_open_positions integer,
  paper_fee_bps integer,
  paper_network_fee_sol numeric,
  open_positions jsonb,
  eligible_candidates jsonb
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
    ), '[]'::jsonb),
    coalesce((
      select jsonb_agg(jsonb_build_object(
        'mint',c.mint,'token_name',c.token_name,'token_symbol',c.token_symbol,
        'source_keys',c.source_keys,'liquidity_usd',c.liquidity_usd,
        'volume_h1_usd',c.volume_h1_usd,'buys_m5',c.buys_m5,
        'sells_m5',c.sells_m5,'change_m5_pct',c.change_m5_pct,
        'independent_buyers_5m',c.independent_buyers_5m,
        'independent_buyers_15m',c.independent_buyers_15m,
        'buy_sol_5m',c.buy_sol_5m,'sell_sol_5m',c.sell_sol_5m,
        'max_buyer_share_5m',c.max_buyer_share_5m,
        'shadow_score',c.shadow_score,'shadow_eligible',c.shadow_eligible,
        'last_seen_at',c.last_seen_at
      ) order by c.shadow_score desc,c.last_seen_at desc)
      from public.sniper_discovery_candidates c
      where c.shadow_eligible is true
        and c.last_seen_at >= now() - interval '3 minutes'
    ), '[]'::jsonb)
  from sniper.dex_live_settings d
  where d.enabled is true
$$;
revoke all on function public.sniper_discovery_paper_snapshot() from public, anon, authenticated;
grant execute on function public.sniper_discovery_paper_snapshot() to service_role;
