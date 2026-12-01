# ZombieCash runtime migration — deployment record

This document records the migration of the ZombieCash production runtime from the former private bot repository into the public ecosystem repository. It supersedes the original pre-cutover checklist below.

## Current production source of truth

- **Public repository:** https://github.com/vovik777-beep/zombcash-world
- **Branch:** `main`
- **Runtime source directory:** `runtime/`
- **FadeHost application:** `zombcash-bot`
- **FadeHost app ID:** `bot_19d96644e41c43ed983e976823426b33`
- **Service URL:** https://zombcash-bot.fadehost.app
- **Deployment entrypoint:** repository-root `start.sh`
- **Current app status checked:** `running` (2026-12-01)
- **Configured source repository checked in FadeHost:** `vovik777-beep/zombcash-world`
- **Latest runtime-code commit observed before documentation-only corrections:** `bd16fc587a6c00909e82475d7c5e30d63e22795e` (2026-11-30)
- **Documentation correction commit:** `bfc9f2d753d4fa00a86191a6f00230fde0e467c5` (2026-12-01)

The FadeHost status response confirms the app name, app ID, running state and configured repository. It does not expose the exact deployed commit SHA; do not claim that the running container is byte-for-byte at the latest GitHub commit unless a deployment record or runtime build metadata confirms it.

The former private repository `vovik777-beep/zombcash-bot` is a historical source repository, **not the repository to edit for current production runtime changes**. Do not confuse the FadeHost application name `zombcash-bot` with the GitHub repository name. The public active repository is `vovik777-beep/zombcash-world`.

## Runtime layout and process topology

The static website remains at the repository root. Production Python source lives under `runtime/`. The root `start.sh` supervises one process slot for each configured worker:

1. ZombieCash API — `runtime/api_server.py`
2. Telegram bot — `runtime/bot.py`
3. News worker — `runtime/news_worker.py`
4. Meme Radar — `runtime/radar_bot.py`
5. Boost Monitor — `runtime/boost_monitor.py`
6. Optional Moltbook agent — `runtime/moltbook_agent.py`, only when `MOLTBOOK_ENABLED=true`

Do not create a second FadeHost app, duplicate Telegram poller, duplicate RSS/news worker, or parallel scheduler. Preserve the existing FadeHost app and persistent volume when making normal code changes.

## Persistent data and secrets

Runtime state belongs in FadeHost's persistent `/data` volume, not Git. Never delete, reset, rename, recreate, or overwrite existing state as part of a code update. Important paths include:

- `/data/auto_post_state.json`
- `/data/auto_post_pending_images/`
- `/data/auto_post_rotation.lock`
- `/data/auto_post_history.json`
- `/data/news_delivery.sqlite3`
- `/data/news_daily_journal.json`
- `/data/community_coins.sqlite3`
- `/data/survival_stats.json`
- `/data/boost_seen_tokens.json`
- `/data/boost_monitor_initialized.json`
- `/data/raid_manager.sqlite3`
- `/data/tv/tv.sqlite3`
- `/data/soi/`
- `/data/site_promo_state.json`
- `/data/moltbook_registration_state.json`

Do not add API keys, Telegram tokens, wallet secrets, private identifiers or environment files to the public repository. Configure deployment-only values in FadeHost environment variables.

The public migration intentionally excluded private Git history, SQLite databases, mutable JSON runtime state, logs, diagnostics, environment files and credentials. Do not restore these items to Git.

## Editorial and worker behavior — verify in source before changing

The migration source defines separate schedules for the main editorial rotation, website spotlights and RSS polling. Treat each schedule independently; never infer one cadence from another. The news worker is designed to use the publisher's original article image and skip stories without a source image rather than generating an AI image. Verify current code and live logs before changing or reporting cadence or publication behavior.

SOI source and tests are retained, but the production source disables SOI collection pending redesign. Do not describe live SOI collection as running unless the code and runtime logs show it.

## Operational rules for future work

1. **Always use `vovik777-beep/zombcash-world`, branch `main`, for production bot/runtime source changes.**
2. Edit runtime files under `runtime/`; use root `start.sh` and root `requirements.txt` as deployment entrypoints.
3. Treat `vovik777-beep/zombcash-bot` as historical/private source only. Do not commit current fixes there unless the user explicitly requests historical maintenance.
4. Before a production change, fetch the current file from public `main`, inspect its SHA and surrounding code, then make the smallest safe change.
5. Keep the separate `zombcash-local-control` repository independent. Within `zombcash-world`, change only the requested paths: `runtime/` for bot/runtime work and root website files for website work.
6. Do not change FadeHost app identity, repository configuration, environment variables, restart the service, or alter persistent data unless the task requires it and the user has authorized that operational action.
7. After a code change, validate the affected files/tests, inspect FadeHost logs and service health, and report the deployed commit only when confirmed.

## Historical migration source

The runtime was copied from private `vovik777-beep/zombcash-bot`, branch `main`, source commit `28fb0b1dfedaa9a88b1e99db37ad06a224a6f608`, into the public `vovik777-beep/zombcash-world` repository under `runtime/`. The former migration staging branch was `migration/full-bot-public`. This is historical provenance, not the current production edit target.

## Last verified operational snapshot

- Checked on: 2026-12-01
- FadeHost app: `zombcash-bot` — `running`
- Configured repository: `vovik777-beep/zombcash-world`
- Public branch: `main`
- Latest runtime-code SHA observed before documentation-only corrections: `bd16fc587a6c00909e82475d7c5e30d63e22795e`
- Documentation correction commit: `bfc9f2d753d4fa00a86191a6f00230fde0e467c5`
- Exact deployed SHA: not exposed by the available FadeHost status response
- Runtime logs showed an image-generation provider HTTP 503 / Pollinations failure during an auto-post attempt; retry was deferred. This is a separate runtime issue, not evidence that the deployment source is incorrect.
