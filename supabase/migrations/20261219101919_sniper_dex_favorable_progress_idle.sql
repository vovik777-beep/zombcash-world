CREATE OR REPLACE FUNCTION public.sniper_live_position_mark(p_mint text, p_price_sol numeric, p_observed_at timestamp with time zone DEFAULT NULL::timestamp with time zone)
 RETURNS integer
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO ''
AS $function$
declare
  v_count integer;
  v_observed_at timestamptz := coalesce(p_observed_at,pg_catalog.now());
begin
  if p_mint is null or p_price_sol is null or p_price_sol <= 0 then
    raise exception 'invalid_live_position_mark';
  end if;
  -- Do not accept a corrupted future observation that could freeze later valid marks.
  IF v_observed_at > pg_catalog.now() + interval '5 seconds' THEN
    RETURN 0;
  END IF;
  update sniper.positions p
     set last_mark_price = p_price_sol,
         last_mark_at = v_observed_at,
         last_movement_at = case
           -- DEX idle tracks new favorable net P&L bands, not oscillations.
           when exists (select 1 from sniper.dex_entry_orders de
                        where de.order_id=p.entry_order_id and de.telegram_id=p.telegram_id and de.mint=p.mint)
           then case
             when coalesce(p.initial_invested_sol,p.invested_sol) > 0
               and floor(greatest(0, ((coalesce(p.realized_proceeds_sol,0) + p.quantity*p_price_sol - coalesce(p.initial_invested_sol,p.invested_sol) - coalesce(p.total_fees_sol,0)) / nullif(coalesce(p.initial_invested_sol,p.invested_sol),0)) * 100))
                   > floor(greatest(0,coalesce(p.peak_net_pnl_pct,0)))
             then v_observed_at
             else coalesce(p.last_movement_at,p.opened_at)
           end
           when p.last_price_sol is null or p.last_price_sol <= 0 then coalesce(p.last_movement_at,v_observed_at)
           when abs((p_price_sol / p.last_price_sol - 1) * 100) >= coalesce(s.min_price_move_pct,0.5) then v_observed_at
           else p.last_movement_at
         end,
         last_price_sol = p_price_sol,
         expected_exit_sol = p.quantity * p_price_sol,
         gross_pnl_sol = coalesce(p.realized_proceeds_sol,0) + (p.quantity * p_price_sol) - coalesce(p.initial_invested_sol,p.invested_sol),
         net_pnl_sol = coalesce(p.realized_proceeds_sol,0) + (p.quantity * p_price_sol) - coalesce(p.initial_invested_sol,p.invested_sol) - coalesce(p.total_fees_sol,0),
         net_pnl_pct = case
           when coalesce(p.initial_invested_sol,p.invested_sol) > 0
           then ((coalesce(p.realized_proceeds_sol,0) + (p.quantity * p_price_sol) - coalesce(p.initial_invested_sol,p.invested_sol) - coalesce(p.total_fees_sol,0)) / coalesce(p.initial_invested_sol,p.invested_sol)) * 100
           else 0 end,
         peak_net_pnl_pct = greatest(coalesce(p.peak_net_pnl_pct,0), case
           when coalesce(p.initial_invested_sol,p.invested_sol) > 0
           then ((coalesce(p.realized_proceeds_sol,0) + (p.quantity * p_price_sol) - coalesce(p.initial_invested_sol,p.invested_sol) - coalesce(p.total_fees_sol,0)) / coalesce(p.initial_invested_sol,p.invested_sol)) * 100
           else 0 end),
         updated_at = pg_catalog.now()
    from sniper.user_settings s
   where p.telegram_id = s.telegram_id
     and p.mint = p_mint
     and p.status = 'open'
     and (p.last_mark_at IS NULL OR v_observed_at >= p.last_mark_at)
     and (p.last_mark_at IS DISTINCT FROM v_observed_at OR
          p.last_mark_price IS DISTINCT FROM p_price_sol);
  get diagnostics v_count = row_count;
  return v_count;
end;
$function$
;
