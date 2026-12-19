-- Independent GMGN discovery strategy switches controlled by the Sniper Settings panel.
alter table public.sniper_smart_money_source_settings
  add column if not exists pump_alert_enabled boolean not null default true,
  add column if not exists fdv_surge_enabled boolean not null default true,
  add column if not exists kol_buy_enabled boolean not null default true;

