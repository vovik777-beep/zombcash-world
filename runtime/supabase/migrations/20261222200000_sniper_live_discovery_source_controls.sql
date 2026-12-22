-- Persist the four Live Discovery branches and their independently controllable sources.
-- The existing singleton is already admin-only and read by the Discovery settings API.
alter table public.sniper_smart_money_source_settings
  add column if not exists discovery_sources jsonb not null default
  '{
    "new_launches":{"enabled":true,"sources":{"pumpdev":true,"pumpportal_launches":true}},
    "dex_selection":{"enabled":true,"sources":{"dexscreener_active":true,"geckoterminal_new_pools":true}},
    "boost_listing":{"enabled":true,"sources":{"dex_latest_boost":true,"dex_top_boost":true,"dex_latest_ads":true}},
    "telegram_social":{"enabled":true,"sources":{"telegram_public":true,"gmgn_telegram":true,"telegram_channels":{"solanatokensnew":true,"pumpfunnewpools":true,"solanadexscreeneralerts":true,"solana_whales_tracker":true}}}
  }'::jsonb;
