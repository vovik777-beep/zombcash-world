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

## Bounded LIVE market capture (staged migration)

Migration `20261222201000_sniper_first_launch_signal_capture.sql` adds disabled-by-default
`first_buy_only_enabled` to the existing Discovery configuration singleton. Apply the
migration, deploy the matching runtime, verify the config RPC and the worker health,
then set the flag true. It is automatically ineffective if an enabled Paper-mode account
exists. Rollback: set the flag false and wait for the five-second settings refresh;
the original SQL New Launches candidate logic is retained. The DB schema may stay.

- Actual New Launches creation and the first independent BUY per buyer wallet
  and mint. The same token may therefore produce one first-entry signal for
  each distinct buyer wallet; subsequent buys by that wallet do not replace
  its first event. The raw Solana signature is retained; individual events are
  keyed by `signature + mint + event_index`, so one transaction can contain
  distinct events for multiple mints or multiple Pump.fun instructions.
- First-buy eligibility is fail-closed: the creation and buy events must carry
  canonical slot/transaction/event ordering, and the capture window must be
  explicitly marked complete. A row without those facts is retained as
  unverified and cannot reach the LIVE candidate function. An unverified first
  observation is never promoted to a later larger buy. This may temporarily
  suppress New Launches until a source can prove continuous coverage; do not
  remove the SQL gate or infer completeness from receive time.
- When a wallet's first observed BUY arrives, the isolated history verifier
  checks `getSignaturesForAddress(mint)` through that exact trade signature,
  locates the launch signature, then fetches full blocks to establish the
  canonical transaction index and decode every Pump.fun trade event in the
  launch-to-buy interval. The wallet's earliest independent BUY in that
  interval is the only event eligible for persistence.
- History verification uses only the configured Helius HTTP RPC, falling back
  to the already configured QuickNode HTTP RPC. It makes at most 1 signature
  request plus 8 block requests per wallet check, runs one verifier at a time,
  paces all RPC requests by at least 500 ms, and permits at most 8 wallet checks per mint
  per rolling minute. No pagination loop, alternate key, paid source, or
  transaction submission is used.
- Missing launch/target signatures, incomplete blocks, missing transaction
  metadata/logs, unsupported block data, request errors, or exhausted budgets
  all leave coverage incomplete. Transactions in the same block as token
  creation are excluded because instruction-level create-versus-buy ordering
  is not inferred.
- A small first buy still consumes that wallet's one-per-mint claim; later buys
  by the same wallet are not relabeled as first buys. A different wallet may
  independently generate its own first-entry signal for the same mint.
  Creator's initial purchase is not an independent buy.
- Only first purchases of at least 0.2 SOL request a compact DexScreener snapshot.
  Missing or delayed metrics produce no eligible entry. Aggregate transaction counts
  are not unique-wallet counts. Existing 1,800 USD cap is kept; the high-cap
  expansion is intentionally not used because the independent-wallet checks are
  no longer present. The runtime's pre-existing 15s live entry age remains in force.
- Boost / Listing and GMGN aggregate observations continue; no trade subscription
  starts solely for these observations. DEX Selection uses a small top-four cohort
  (45-second raw tick window) only while its branch and LIVE opt-in are enabled.
- Live positions remain protected; price marks and SELL, reconciliation, execution
  checks, account limits, TP/SL and wallet state are not changed.
- If Supabase is unavailable, candidate collection pauses instead of repeatedly
  queuing stale market writes. The existing circuit / SELL priority is retained.
- Migration `20261223090000_sniper_composite_trade_identity_and_verified_first_buy.sql`
  replaces signature-only uniqueness with `(signature,mint,event_index)` and
  adds fail-closed launch/buy order and coverage metadata. Rollback must restore
  the prior writer and uniqueness only after verifying no composite-key
  collisions; do not discard event_index data.
- Verify `firstBuyOnlyEnabled`, `firstBuySignalsCaptured`,
  `firstBuyAggregatorSnapshots`, `marketTicksFiltered`, `firstBuyCaptureErrors`,
  unverified/incomplete first-buy counts and position-price updates in runtime
  status before leaving the flag enabled.
