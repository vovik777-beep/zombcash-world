# Sniper Live recovery log

Last reviewed: 2026-12-03 (UTC)

## User's required operating behavior
- New-token discovery and trade-stream subscriptions must run only while Auto Sniper is enabled.
- Turning Auto Sniper off must stop discovery and unsubscribe/close discovery streams.
- Do not run background discovery while the user is idle; this is a deliberate resource-saving requirement.
- Never arm Live or submit real orders as a diagnostic step.

## Confirmed state during review
- FadeHost app `zombcash-bot` was `running`.
- Supabase `sniper_live_engine_health()` returned `ready=true`; all 18 reported checks were true.
- For Telegram account 8461681081, `sniper_user_settings_get` returned `mode=live`, `enabled=false`, `live_armed=false`.
- Wallet record was `status=active`, `custody_mode=managed`.
- Wallet reconciliation state remained `baseline_pending_history`; no reconciled balance or discrepancy was available.
- Thus Live is selected but not armed. Database engine health alone does not establish that Live preflight is available.
- Server Live preflight additionally requires: code readiness (HELIUS_RPC_URL and trade-local URL), global `SNIPER_LIVE_TRADING_ENABLED` switch, successful live RPC probe, and DB health. The actual current values of global switch and RPC probe were not exposed by read-only FadeHost tools during this review.
- `sniper_settings_update` rejects activation with HTTP 503 if any preflight gate is false; the browser UI reports the blocked gate. It also requires explicit confirmation and a valid authenticated Telegram session.

## Frontend fix
- Fixed fullscreen grid layout for the dynamically inserted `.zs-live-account-banner`; added an explicit row and wrapping/centering rules.
- Website commit: `4dae5722b25d038a42820bf809f4d4526c784d1e` (`sniper-demo.js`).

## Next diagnostic sequence
1. Capture the authenticated `GET /api/sniper/live-status` response immediately before pressing Start Live; record `codeReady`, `databaseReady`, `globalEnabled`, `rpcOperational`, `available`.
2. Capture the exact `POST /api/sniper/settings` response after explicit confirmation; record HTTP status and error code/message. Do not retry by enabling blindly.
3. If preflight says `globalEnabled=false`, inspect FadeHost deployment setting `SNIPER_LIVE_TRADING_ENABLED`; do not turn it on without operator approval and a successful RPC probe.
4. If `rpcOperational=false`, inspect Helius RPC URL validity/quota/network reachability. Do not bypass the RPC check.
5. Finish wallet transaction-history reconciliation before relying on the displayed wallet balance for trading decisions.
6. Verify website fullscreen banner after Pages deployment.

## Notes
- Paper position watchdogs and existing-position price refresh are separate from new-token discovery. They may continue to maintain already-open Paper positions; this must not be mistaken for continuous discovery.
- Keep discovery opt-in logic tied to persisted Auto Sniper enabled state. Do not disable another user's opt-in to force the shared feed off.
