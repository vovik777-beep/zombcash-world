# Sniper source switches

All switches are optional environment variables on the bot host. They default to enabled, preserving the existing source mix. Set a value to `false`, `0`, `off`, or `disabled` to stop only that source; restart the app after changing a value.

## Candidate discovery

- `SNIPER_SOURCE_SOCIAL_DISCOVERY` — master switch for the social/listing discovery worker.
- `SNIPER_SOURCE_DEXSCREENER` — master switch for the DexScreener discovery family.
- `SNIPER_SOURCE_DEX_LATEST_BOOST` — latest token boosts.
- `SNIPER_SOURCE_DEX_TOP_BOOST` — top token boosts.
- `SNIPER_SOURCE_DEX_LATEST_ADS` — latest ads.
- `SNIPER_SOURCE_TELEGRAM_PUBLIC` — public Telegram channel scraping.
- `SNIPER_SOURCE_TELEGRAM_<CHANNEL>` — one public Telegram channel, where channel name is uppercased and non-alphanumeric characters become underscores. Example: `SNIPER_SOURCE_TELEGRAM_SOLANA_WHALES_TRACKER=false`.

## Live Terminal Discovery controls

The admin-only Live Terminal Settings panel persists four independent branches in
`sniper_smart_money_source_settings.discovery_sources`. Changes are read by the
A background settings task refreshes the persisted config every five seconds; each collector applies it on its next loop/message check, without a Worker restart.

- **New Launches** — PumpDev and PumpPortal launch-event ingestion (PumpPortal trade messages for already-subscribed mints remain available to position monitoring).
- **DEX Selection** — active DexScreener profiles and GeckoTerminal new pools.
- **Boost / Listing** — DexScreener latest boosts, top boosts, and latest ads.
- **Telegram / Social** — public Telegram channels (including per-channel switches) and GMGN Telegram.

A disabled branch suppresses every source in that branch. A disabled source does not
suppress its siblings. The existing environment switches remain additional host-level
kill switches and can still disable a source regardless of the database setting.

## Trade/event feeds

- `SNIPER_SOURCE_PUMPDEV` — PumpDev websocket source.
- `SNIPER_SOURCE_DEXSCREENER_ACTIVE` — active DexScreener scanner.
- `SNIPER_SOURCE_HELIUS` — Helius standard websocket trade feed (its existing QuickNode fallback remains inside this provider worker).
- `SNIPER_SOURCE_PUBLICNODE_YELLOWSTONE` — PublicNode Yellowstone shadow observer.

## GMGN signal feed

- `GMGN_TG_ENABLED` — startup-level master switch for the GMGN Telegram MTProto listener; defaults to enabled when credentials are configured. At runtime, the listener also follows the shared Auto Sniper ON/PAUSE state through the authenticated `/api/sniper/gmgn-status` endpoint. PAUSE disconnects the listener and rejects late GMGN ingestion; START reconnects it.

## Safety

- These switches disable ingestion only; they do not alter entry filters, order sizing, TP/SL, loss limits, slippage, or wallet protections.
- Disabling Helius also removes that feed's QuickNode failover because both are managed by the same worker.
- Disabling discovery does not delete historical candidate rows.
- GMGN has a separate Telegram listener process, but at runtime it now follows the shared Auto Sniper pause event; the API rejects late GMGN events while paused.
- Live execution and order reconciliation are intentionally not switched off by source controls. Auto Sniper PAUSE blocks new Live BUY candidate submissions while preserving SELL/TP/SL monitoring, fill/order reconciliation, parked-position recovery, and approved SOL rent-reclaim processing.
