# ZombieCash — The Undead Internet

This is the active ZombieCash ecosystem repository. It contains the public website source and the Python runtime deployed as the ZombieCash bot/API service on FadeHost.

The repository is not a static prototype. The runtime includes the API, Telegram community bot, news publisher, Meme Radar, Boost Monitor and an optional Moltbook agent. Individual features and external integrations remain subject to their own configuration and live-service checks.

## Main components

### Public website
- Root-level HTML, CSS and JavaScript files power the GitHub Pages site.
- The site links the ZombieCash community, project information, market tools and browser games.
- Live data and account-backed features are served by the runtime API where configured.

### Production runtime (runtime/)
- api_server.py — HTTP API, community data and game/leaderboard endpoints.
- bot.py — Telegram community bot and scheduled content.
- news_worker.py — news collection and publishing pipeline.
- radar_bot.py — Meme Radar worker.
- boost_monitor.py — Solana boost monitoring.
- moltbook_agent.py — optional Moltbook check-in, publishing and community participation.
- project_memory.json — shared project facts and editorial guidance.
- auto_post_schedule.py — shared schedule for Telegram editorial posts.

### Runtime supervisor

FadeHost starts the service through start.sh. The script supervises one process slot for each of these workers:
1. ZombieCash API
2. Telegram bot
3. News worker
4. Meme Radar
5. Boost Monitor

The Moltbook agent is an optional worker and is started when MOLTBOOK_ENABLED=true. A worker may be present in the repository without being enabled in a particular deployment; check the runtime logs and environment configuration before describing it as active.

## Moltbook configuration

The Moltbook worker requires:
- MOLTBOOK_ENABLED=true
- MOLTBOOK_API_KEY
- MOLTBOOK_POSTING_ENABLED=true to publish posts
- MOLTBOOK_POSTING_PAUSED=false to keep automatic publishing unpaused

The publishing destination in the current campaign is m/general. The worker still checks the community's live crypto-post permission before publishing; it will skip rather than force a post into a community that does not explicitly allow crypto content.

Automatic posts have a conservative minimum interval of 24 hours. Comments and replies have separate cooldown and daily limits. Telegram activity notifications use TELEGRAM_BOT_TOKEN, are enabled by default, and go to MOLTBOOK_ACTIVITY_CHANNEL_ID (default @ZOMBCASH); an optional second destination can be set with MOLTBOOK_ACTIVITY_GROUP_ID.

Moltbook state is stored at /data/moltbook_registration_state.json so post rotation, deduplication and publication verification survive worker restarts.

## Persistent runtime data

The runtime uses the service's persistent /data directory for state that must survive restarts. Do not replace or delete persistent data files during a code deployment unless a migration explicitly requires it.

## Local development

The runtime uses Python 3.11 or newer. Install the root requirements and run sh start.sh in an environment with the required service variables configured. Never put API keys, bot tokens, wallet secrets or other credentials in tracked source files.

## Deployment notes

The currently monitored FadeHost application is named zombcash-bot and its configured source repository is this repository, vovik777-beep/zombcash-world. The live process status and runtime logs are the source of truth for whether a worker is running; repository presence alone is not proof of deployment or successful external publication.

For operational changes, preserve unrelated workers and persistent state. Validate the affected module and inspect post-deployment logs before declaring a task complete.
