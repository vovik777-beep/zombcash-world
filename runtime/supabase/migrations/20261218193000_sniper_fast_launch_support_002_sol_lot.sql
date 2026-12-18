-- Allow the configured 0.02 SOL fast-launch lot without weakening signal-quality gates.
do $$
declare v_definition text;
begin
  v_definition := pg_catalog.pg_get_functiondef('public.sniper_live_entry_candidates()'::regprocedure);
  if strpos(v_definition, 'b.max_trade_sol=0.002') = 0
     or strpos(v_definition, 'q.max_trade_sol IN (0.002,0.01)') = 0 then
    raise exception 'Unexpected sniper_live_entry_candidates definition; review before applying';
  end if;
  v_definition := replace(v_definition, 'b.max_trade_sol=0.002', 'b.max_trade_sol IN (0.002,0.01,0.02)');
  v_definition := replace(v_definition, 'q.max_trade_sol IN (0.002,0.01)', 'q.max_trade_sol IN (0.002,0.01,0.02)');
  execute v_definition;
end $$;

alter table sniper.fast_launch_live_settings
  drop constraint if exists fast_launch_live_settings_lot_sol_check;
alter table sniper.fast_launch_live_settings
  add constraint fast_launch_live_settings_lot_sol_check
  check (lot_sol = any (array[0.002::numeric,0.01::numeric,0.02::numeric]));