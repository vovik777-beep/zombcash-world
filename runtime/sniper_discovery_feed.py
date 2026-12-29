from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import weakref
from collections import deque
from datetime import datetime, timezone
from urllib.parse import quote

from aiohttp import ClientSession, ClientTimeout

from shrine_trade_feed import enqueue_fresh_launch_mint, shrine_socket_shard_index
from sniper_signal_capture import DEX_MAX_ACTIVE_MINTS
from sniper_lp_guard import LP_GUARD, CONVENTIONAL_DEX
from smart_money_shadow_policy import evaluate_shadow_exit

log = logging.getLogger("zombcash.sniper.discovery")
DEX_API = "https://api.dexscreener.com"
GECKO_API = "https://api.geckoterminal.com/api/v2"
# Fast Boost / Listing collection cadence; GMGN keeps its independent DB polling.
POLL_SECONDS = max(15, min(60, int(os.getenv("SNIPER_DISCOVERY_POLL_SECONDS", "30"))))
GMGN_FAST_POLL_SECONDS = 25
GMGN_FAST_MAX_MINTS = 25
GMGN_RETRY_SECONDS = 60
MAX_MINTS = 180
MINT_RE = re.compile(r"(?<![1-9A-HJ-NP-Za-km-z])[1-9A-HJ-NP-Za-km-z]{32,44}(?![1-9A-HJ-NP-Za-km-z])")
WRAPPED_SOL = "So11111111111111111111111111111111111111112"

_DISCOVERY_SUBSCRIPTION_UNTIL: dict[str, float] = {}
DISCOVERY_SUBSCRIPTION_TTL_SECONDS = 600
# Raw DEX tape lasts 45 seconds: allow renewed capture after 60s, while
# retaining the existing provider-wide per-window and per-sweep budgets.
DEX_DISCOVERY_REWATCH_SECONDS = 60
DEX_DISCOVERY_WATCH_SHORTLIST = 48
DISCOVERY_SUBSCRIPTION_BATCH = 30
DISCOVERY_SUBSCRIPTION_WINDOW_SECONDS = 120
_GMGN_SUBSCRIPTION_TIMES = deque()
_OTHER_SUBSCRIPTION_TIMES = deque()
DEX_SOURCE_BACKOFF_UNTIL = 0.0
DEX_SOURCE_BACKOFF_SECONDS = 180
DEX_TRENDING_BACKOFF_UNTIL = 0.0
DEX_TRENDING_BACKOFF_SECONDS = 300

# GMGN fast and general Discovery collectors share one candidate table.
# Serialize their writes and coalesce identical observations arriving together.
_DISCOVERY_INGEST_LOCKS = weakref.WeakKeyDictionary()
_DISCOVERY_INGEST_RECENT: dict[str, tuple[float, str]] = {}
_DISCOVERY_INGEST_DEDUPE_SECONDS = 5.0
_DISCOVERY_INGEST_RECENT_MAX = 10000


def _discovery_ingest_lock():
    loop = asyncio.get_running_loop()
    lock = _DISCOVERY_INGEST_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _DISCOVERY_INGEST_LOCKS[loop] = lock
    return lock

DEFAULT_TELEGRAM_CHANNELS = (
    "solanatokensnew",
    "pumpfunnewpools",
    "solanadexscreeneralerts",
    "solana_whales_tracker",
)
DEFAULT_X_ACCOUNTS = (
    "blknoiz06", "theunipcs", "SOLWHALEDYOR",
    "Pumpfun", "dexscreener", "birdeye_so",
)


def _num(value, default=0.0):
    try:
        result = float(value)
        return result if result == result and abs(result) != float("inf") else default
    except (TypeError, ValueError):
        return default


def _optional_nonnegative(value):
    """Missing/invalid market data is not a measured zero."""
    result = _num(value, None)
    return result if result is not None and result >= 0 else None


def _optional_count(value):
    result = _optional_nonnegative(value)
    return int(result) if result is not None else None


def _csv_env(name, fallback):
    raw = os.getenv(name, "").strip()
    if not raw:
        return list(fallback)
    return [x.strip().lstrip("@") for x in raw.split(",") if x.strip()]

def _source_enabled(name: str, default: bool = True) -> bool:
    """Per-source kill switch. Values 0/false/off/disabled turn a feed off."""
    raw = os.getenv(name, str(default)).strip().lower()
    return raw not in {"0", "false", "no", "off", "disabled"}


DEFAULT_DISCOVERY_SOURCE_SETTINGS = {
    "new_launches": {"enabled": True, "sources": {"pumpdev": True, "pumpportal_launches": True}},
    "dex_selection": {"enabled": True, "sources": {
        "dexscreener_active": True, "geckoterminal_new_pools": True,
        "dexscreener_trending_5m": True, "geckoterminal_trending_5m": True,
        "dexscreener_profiles_flow": True,
    }},
    "boost_listing": {"enabled": True, "sources": {
        "dex_latest_boost": True, "dex_top_boost": True, "dex_latest_ads": True,
    }},
    "telegram_social": {"enabled": True, "sources": {
        "telegram_public": True, "gmgn_telegram": True,
        "telegram_channels": {
            "solanatokensnew": True, "pumpfunnewpools": True,
            "solanadexscreeneralerts": True, "solana_whales_tracker": True,
        },
    }},
    "pre_launch_entry": {"enabled": False, "sources": {}},
}


def _discovery_settings_normalize(value):
    config = json.loads(json.dumps(DEFAULT_DISCOVERY_SOURCE_SETTINGS))
    if not isinstance(value, dict):
        return config
    for branch, defaults in config.items():
        incoming = value.get(branch)
        if not isinstance(incoming, dict):
            continue
        if isinstance(incoming.get("enabled"), bool):
            defaults["enabled"] = incoming["enabled"]
        sources = incoming.get("sources")
        if not isinstance(sources, dict):
            continue
        for key in list(defaults["sources"]):
            if key == "telegram_channels":
                channels = sources.get(key)
                if isinstance(channels, dict):
                    for channel, enabled in channels.items():
                        normalized = re.sub(r"[^a-z0-9_]+", "_", str(channel).lower()).strip("_")
                        if normalized and len(normalized) <= 64 and isinstance(enabled, bool):
                            defaults["sources"][key][normalized] = enabled
            elif isinstance(sources.get(key), bool):
                defaults["sources"][key] = sources[key]
    return config


def discovery_source_enabled(feed_state, branch: str, source=None) -> bool:
    """Check persisted branch/source controls; callers also honor legacy ENV switches."""
    config = _discovery_settings_normalize((feed_state or {}).get("discoverySourceSettings"))
    branch_config = config.get(branch) or {}
    if branch_config.get("enabled") is False:
        return False
    if source:
        sources = branch_config.get("sources") or {}
        if source.startswith("telegram:"):
            channel = source.split(":", 1)[1]
            channels = sources.get("telegram_channels") or {}
            if channels.get(channel) is False:
                return False
        elif sources.get(source) is False:
            return False
    return True


async def discovery_source_settings_worker(supabase_request, feed_state, *, interval=5):
    """Refresh persisted Discovery switches for all collectors without restarting workers."""
    while True:
        if not getattr(supabase_request, "db_available", lambda: True)():
            await asyncio.sleep(max(5, interval))
            continue
        try:
            if (feed_state.get("_signalCaptureRpcMissing") is True
                    and time.monotonic() >= float(feed_state.get("_signalCaptureRpcRetryAt", 0))):
                feed_state["_signalCaptureRpcMissing"] = False
            if feed_state.get("_signalCaptureRpcMissing") is not True:
                try:
                    row = await supabase_request("POST", "rpc/sniper_signal_capture_config", payload={})
                    if not isinstance(row, dict):
                        raise RuntimeError("signal_capture_config_unavailable")
                    feed_state["firstBuyOnlyEnabled"] = row.get("first_buy_only_enabled") is True
                    feed_state["dexLiveCaptureEnabled"] = row.get("dex_live_enabled") is True
                except Exception as rpc_error:
                    # A pre-migration server uses the original read, probing at
                    # most once/minute so deployment can finish without a restart.
                    error = str(rpc_error).lower()
                    if not any(marker in error for marker in ("pgrst202", "404", "could not find the function", "signal_capture_rpc_missing")):
                        raise
                    feed_state["_signalCaptureRpcMissing"] = True
                    feed_state["_signalCaptureRpcRetryAt"] = time.monotonic() + 60
            if feed_state.get("_signalCaptureRpcMissing") is True:
                rows = await supabase_request(
                    "GET", "sniper_smart_money_source_settings",
                    params={"select": "discovery_sources,updated_at", "singleton": "eq.true", "limit": "1"},
                )
                row = rows[0] if isinstance(rows, list) and rows else {}
                feed_state["firstBuyOnlyEnabled"] = False
                feed_state["dexLiveCaptureEnabled"] = False
            feed_state["discoverySourceSettings"] = _discovery_settings_normalize(
                row.get("discovery_sources") if isinstance(row, dict) else None
            )
            feed_state["discoverySourceSettingsUpdatedAt"] = row.get("updated_at") if isinstance(row, dict) else None
            feed_state["discoverySourceSettingsStatus"] = "ready"
            feed_state["discoverySourceSettingsError"] = None
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            feed_state["discoverySourceSettingsStatus"] = (
                "stale" if isinstance(feed_state.get("discoverySourceSettings"), dict) else "unavailable"
            )
            feed_state["discoverySourceSettingsError"] = type(exc).__name__
            log.warning("[Discovery] Source settings refresh unavailable (%s)", type(exc).__name__)
        await asyncio.sleep(max(2, interval))



def _remember(bucket, mint, source, detail=None):
    if not MINT_RE.fullmatch(str(mint or "")):
        return
    row = bucket.setdefault(mint, {"sources": set(), "details": {}})
    row["sources"].add(source)
    if detail:
        previous = row["details"].get(source) or {}
        # Provider profile feeds are repeatedly polled. Keep their payload-change
        # timestamp stable while refreshing a separate last-observed timestamp.
        # Event/message sources retain their original event freshness semantics.
        observed_at = datetime.now(timezone.utc).isoformat()
        refresh_presence = source in {
            "dexscreener_active", "geckoterminal_new_pools",
            "dex_latest_boost", "dex_top_boost", "dex_latest_ads",
            "dexscreener_trending_5m", "geckoterminal_trending_5m",
        }
        observed = {**detail, "observed_at": observed_at}
        if refresh_presence:
            observed["last_observed_at"] = observed_at
        is_not_older = (
            not previous.get("source_message_at")
            or str(detail.get("source_message_at") or "") >= str(previous["source_message_at"])
        )
        ignored_timestamps = {"observed_at", "last_observed_at"} if refresh_presence else {"observed_at"}
        previous_content = {
            key: value for key, value in previous.items() if key not in ignored_timestamps
        }
        if is_not_older and previous_content != detail:
            row["details"][source] = observed
        elif is_not_older and refresh_presence:
            # This timestamp proves the provider returned the same profile again.
            previous["last_observed_at"] = observed_at
            row["details"][source] = previous


def _merge_discovery_ingest_rows(rows):
    """Merge duplicate mints before one INSERT ... ON CONFLICT batch."""
    merged = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        mint = str(row.get("mint") or "").strip()
        if not MINT_RE.fullmatch(mint):
            continue
        current = merged.setdefault(mint, {"mint": mint})
        for key, value in row.items():
            if key == "source_keys":
                current[key] = sorted(set(current.get(key) or ()) | set(value or ()))
            elif key == "market_observed_fields":
                current[key] = sorted(set(current.get(key) or ()) | set(value or ()))
            elif key == "source_details" and isinstance(value, dict):
                details = dict(current.get(key) or {})
                for source, detail in value.items():
                    if not isinstance(detail, dict):
                        continue
                    previous = details.get(source) or {}
                    previous_at = str(previous.get("source_message_at") or "")
                    incoming_at = str(detail.get("source_message_at") or "")
                    if not previous or not previous_at or not incoming_at or incoming_at >= previous_at:
                        details[source] = detail
                current[key] = details
            elif key == "source_mentions":
                current[key] = max(int(current.get(key) or 0), int(value or 0))
            elif value is not None or key not in current:
                current[key] = value
    return list(merged.values())


def _discovery_row_fingerprint(row):
    """Ignore volatile observation timestamps while retaining meaningful source/market changes."""
    normalized = dict(row)
    normalized["source_keys"] = sorted(set(normalized.get("source_keys") or ()))
    normalized["market_observed_fields"] = sorted(set(normalized.get("market_observed_fields") or ()))
    details = normalized.get("source_details")
    if isinstance(details, dict):
        normalized["source_details"] = {
            source: {key: value for key, value in detail.items() if key not in {"observed_at", "last_observed_at"}}
            if isinstance(detail, dict) else detail
            for source, detail in details.items()
        }
    return json.dumps(normalized, sort_keys=True, separators=(",", ":"), default=str)


async def _persist_discovery_batch(supabase_request, rows):
    """Serialize discovery writers and skip identical cross-worker observations for five seconds."""
    merged = _merge_discovery_ingest_rows(rows or [])
    if not merged:
        return 0
    async with _discovery_ingest_lock():
        now = time.monotonic()
        if len(_DISCOVERY_INGEST_RECENT) > _DISCOVERY_INGEST_RECENT_MAX:
            cutoff = now - _DISCOVERY_INGEST_DEDUPE_SECONDS
            for mint, (seen_at, _) in list(_DISCOVERY_INGEST_RECENT.items()):
                if seen_at < cutoff:
                    _DISCOVERY_INGEST_RECENT.pop(mint, None)
        pending = []
        fingerprints = {}
        for row in merged:
            mint = row["mint"]
            fingerprint = _discovery_row_fingerprint(row)
            recent = _DISCOVERY_INGEST_RECENT.get(mint)
            if recent and now - recent[0] < _DISCOVERY_INGEST_DEDUPE_SECONDS and recent[1] == fingerprint:
                continue
            pending.append(row)
            fingerprints[mint] = fingerprint
        if not pending:
            return 0
        stored = await supabase_request(
            "POST", "rpc/sniper_discovery_ingest_batch", payload={"p_rows": pending}
        )
        stored_at = time.monotonic()
        for mint, fingerprint in fingerprints.items():
            _DISCOVERY_INGEST_RECENT[mint] = (stored_at, fingerprint)
        return stored


async def _json(session, url, *, headers=None, params=None):
    async with session.get(url, headers=headers, params=params) as response:
        if response.status == 429:
            raise RuntimeError("provider_rate_limited")
        response.raise_for_status()
        return await response.json(content_type=None)


async def _load_dex_sources(session, bucket, stats, feed_state=None):
    global DEX_SOURCE_BACKOFF_UNTIL
    endpoints = tuple(
        (source, url) for source, url, switch in (
            ("dex_latest_boost", f"{DEX_API}/token-boosts/latest/v1", "SNIPER_SOURCE_DEX_LATEST_BOOST"),
            ("dex_top_boost", f"{DEX_API}/token-boosts/top/v1", "SNIPER_SOURCE_DEX_TOP_BOOST"),
            ("dex_latest_ads", f"{DEX_API}/ads/latest/v1", "SNIPER_SOURCE_DEX_LATEST_ADS"),
        ) if (_source_enabled(switch) and discovery_source_enabled(feed_state or {}, "boost_listing", source))
    )
    for source, _url, switch in (
        ("dex_latest_boost", "", "SNIPER_SOURCE_DEX_LATEST_BOOST"),
        ("dex_top_boost", "", "SNIPER_SOURCE_DEX_TOP_BOOST"),
        ("dex_latest_ads", "", "SNIPER_SOURCE_DEX_LATEST_ADS"),
    ):
        if not _source_enabled(switch) or not discovery_source_enabled(feed_state or {}, "boost_listing", source):
            stats[source] = "disabled"
    if not endpoints:
        return
    if time.monotonic() < DEX_SOURCE_BACKOFF_UNTIL:
        for source, _url in endpoints:
            stats[source] = "backoff"
        return
    for source, url in endpoints:
        try:
            raw = await _json(session, url)
            rows = raw if isinstance(raw, list) else []
            for item in rows:
                if str(item.get("chainId") or "").lower() != "solana":
                    continue
                mint = str(item.get("tokenAddress") or "").strip()
                _remember(bucket, mint, source, {
                    "url": str(item.get("url") or "")[:300],
                    "amount": _num(item.get("amount") or item.get("totalAmount")),
                    "description": str(item.get("description") or "")[:240],
                })
            stats[source] = len(rows)
        except Exception as exc:
            stats[source] = 0
            message = str(exc).lower()
            if "rate_limited" in message or "429" in message:
                DEX_SOURCE_BACKOFF_UNTIL = time.monotonic() + DEX_SOURCE_BACKOFF_SECONDS
                log.warning("[Discovery] DexScreener rate limit; all DexScreener source calls paused for %ss",
                            DEX_SOURCE_BACKOFF_SECONDS)
                break
            log.info("[Discovery] %s unavailable (%s)", source, type(exc).__name__)


async def _load_dexscreener_active(session, bucket, stats, feed_state=None):
    """Collect latest and periodically updated Solana token profiles with bounded polling."""
    global DEX_SOURCE_BACKOFF_UNTIL
    source = "dexscreener_active"
    flow_source = "dexscreener_profiles_flow"
    state = feed_state if isinstance(feed_state, dict) else {}
    active_enabled = (_source_enabled("SNIPER_SOURCE_DEXSCREENER_ACTIVE", True)
                      and discovery_source_enabled(state, "dex_selection", source))
    flow_enabled = discovery_source_enabled(state, "dex_selection", flow_source)
    if not active_enabled and not flow_enabled:
        stats[source] = "disabled"
        stats[source + "_recent_updates"] = "disabled"
        stats[flow_source] = "disabled"
        return
    if time.monotonic() < DEX_SOURCE_BACKOFF_UNTIL:
        stats[source] = "backoff"
        stats[source + "_recent_updates"] = "backoff"
        return

    # Latest profiles are checked on the existing discovery cadence. Recently
    # updated profiles add coverage, but are polled at most once per minute.
    endpoints = [("latest", f"{DEX_API}/token-profiles/latest/v1")]
    now = time.monotonic()
    next_recent_at = float(state.get("_dexscreenerRecentUpdatesNextAt", 0) or 0)
    if now >= next_recent_at:
        state["_dexscreenerRecentUpdatesNextAt"] = now + 60.0
        endpoints.append(("recent_updates", f"{DEX_API}/token-profiles/recent-updates/v1"))

    counts = {"latest": 0, "recent_updates": 0}
    for feed_name, url in endpoints:
        try:
            raw = await _json(session, url)
            rows = raw if isinstance(raw, list) else []
            for rank, item in enumerate(rows, 1):
                if not isinstance(item, dict) or str(item.get("chainId") or "").lower() != "solana":
                    continue
                mint = str(item.get("tokenAddress") or "").strip()
                if not MINT_RE.fullmatch(mint):
                    continue
                detail = {
                    "url": str(item.get("url") or "")[:300],
                    "description": str(item.get("description") or "")[:240],
                    "icon": str(item.get("icon") or "")[:300],
                    "header": str(item.get("header") or "")[:300],
                    "profile_feed": feed_name,
                    "rank": rank,
                }
                if active_enabled:
                    previous = (bucket.get(mint) or {}).get("details", {}).get(source) or {}
                    profile_feeds = set(previous.get("profile_feeds") or ())
                    profile_feeds.add(feed_name)
                    _remember(bucket, mint, source, {
                        **detail,
                        "profile_feeds": sorted(profile_feeds),
                    })
                if flow_enabled:
                    _remember(bucket, mint, flow_source, {
                        **detail,
                        "discovery_lane": "flow_only",
                    })
                counts[feed_name] += 1
        except Exception as exc:
            message = str(exc).lower()
            if "rate_limited" in message or "429" in message:
                DEX_SOURCE_BACKOFF_UNTIL = time.monotonic() + DEX_SOURCE_BACKOFF_SECONDS
                log.warning("[Discovery] DexScreener Active rate-limited; pausing DexScreener calls for %ss",
                            DEX_SOURCE_BACKOFF_SECONDS)
                break
            log.info("[Discovery] DexScreener Active %s unavailable (%s)", feed_name, type(exc).__name__)

    stats[source] = counts["latest"] + counts["recent_updates"] if active_enabled else "disabled"
    stats[source + "_latest"] = counts["latest"] if active_enabled else "disabled"
    stats[source + "_recent_updates"] = counts["recent_updates"] if active_enabled else "disabled"
    stats[flow_source] = counts["latest"] + counts["recent_updates"] if flow_enabled else "disabled"


async def _load_gecko_new_pools(session, bucket, stats, feed_state=None):
    source = "geckoterminal_new_pools"
    if not discovery_source_enabled(feed_state or {}, "dex_selection", source):
        stats[source] = "disabled"
        return
    try:
        raw = await _json(session, f"{GECKO_API}/networks/solana/new_pools",
                          headers={"accept": "application/json"})
        rows = (raw.get("data") or []) if isinstance(raw, dict) else []
        for item in rows:
            attrs = item.get("attributes") or {}
            relationships = item.get("relationships") or {}
            base = ((relationships.get("base_token") or {}).get("data") or {}).get("id") or ""
            mint = str(base).removeprefix("solana_")
            _remember(bucket, mint, source, {
                "pool": str(attrs.get("address") or "")[:128],
                "name": str(attrs.get("name") or "")[:120],
                "reserve_usd": _optional_nonnegative(attrs.get("reserve_in_usd")),
            })
        stats[source] = len(rows)
    except Exception as exc:
        stats[source] = 0
        log.info("[Discovery] GeckoTerminal unavailable (%s)", type(exc).__name__)



def _walk_dexscreener_trending_pairs(value):
    found, stack = [], [value]
    while stack and len(found) < 100:
        current = stack.pop()
        if isinstance(current, dict):
            base = current.get("baseToken")
            if str(current.get("chainId") or "").lower() == "solana" and isinstance(base, dict) and MINT_RE.fullmatch(str(base.get("address") or "")):
                found.append(current)
            else:
                stack.extend(current.values())
        elif isinstance(current, list):
            stack.extend(current[:500])
    return found


def _parse_dexscreener_trending_html(html):
    text = str(html or "")
    decoder = json.JSONDecoder()
    for pattern in (r"(?:window\.)?__SERVER_DATA\s*=\s*", r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>'):
        match = re.search(pattern, text, re.I)
        if not match:
            continue
        payload = text[match.end():].split("</script>", 1)[0].strip()
        payload = payload.rstrip().removesuffix(";")
        try:
            parsed, _ = decoder.raw_decode(payload)
        except (ValueError, TypeError):
            # DexScreener embeds a JavaScript object literal in some page builds
            # (not strict JSON: unquoted keys, single quotes, trailing commas).
            # Parse that data-only literal with JSON5; never execute page scripts.
            try:
                import json5
                parsed = json5.loads(payload)
            except (ImportError, ValueError, TypeError):
                continue
        rows = _walk_dexscreener_trending_pairs(parsed)
        if rows:
            return rows
    return []



def _extract_dexscreener_trending_pair_ids(html, *, limit=30):
    """Fallback for page builds that render pair links but omit embedded JSON."""
    text = str(html or "")
    found = []
    seen = set()
    for match in re.finditer(r'''href=["'](?:https://dexscreener\.com)?/solana/([1-9A-HJ-NP-Za-km-z]{32,44})(?:[?#"'])''', text, re.I):
        pair_id = match.group(1)
        if pair_id not in seen:
            seen.add(pair_id)
            found.append(pair_id)
        if len(found) >= max(1, min(30, int(limit))):
            break
    return found


async def _load_dexscreener_trending_5m(session, bucket, stats, feed_state=None):
    global DEX_TRENDING_BACKOFF_UNTIL
    source = "dexscreener_trending_5m"
    if not discovery_source_enabled(feed_state or {}, "dex_selection", source):
        stats[source] = "disabled"
        return
    if time.monotonic() < DEX_TRENDING_BACKOFF_UNTIL:
        stats[source] = "backoff"
        return
    url = "https://dexscreener.com/solana?rankBy=trendingScoreM5&order=desc"
    try:
        async with session.get(url, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": "https://dexscreener.com/solana",
        }) as response:
            if response.status == 429:
                raise RuntimeError("provider_rate_limited")
            if response.status == 403:
                raise RuntimeError("provider_access_denied")
            response.raise_for_status()
            html = await response.text()
        rows = _parse_dexscreener_trending_html(html)
        if not rows:
            # DexScreener sometimes renders the ranked list as pair links without
            # exposing the JSON object in the initial HTML. Resolve the first
            # 30 ranked Solana pools in one documented batched pair request.
            pair_ids = _extract_dexscreener_trending_pair_ids(html, limit=30)
            if pair_ids:
                payload = await _json(
                    session,
                    f"{DEX_API}/latest/dex/pairs/solana/{','.join(pair_ids)}",
                )
                pairs = payload.get("pairs") or [] if isinstance(payload, dict) else []
                by_pair = {str(item.get("pairAddress") or ""): item for item in pairs if isinstance(item, dict)}
                rows = [by_pair[pair_id] for pair_id in pair_ids if pair_id in by_pair]
        accepted = 0
        for rank, item in enumerate(rows, 1):
            mint = str((item.get("baseToken") or {}).get("address") or "").strip()
            if not MINT_RE.fullmatch(mint):
                continue
            _remember(bucket, mint, source, {
                "discovery_lane": "trending_5m", "rank": rank,
                "pair": str(item.get("pairAddress") or "")[:128],
                "dex_id": str(item.get("dexId") or "")[:64],
                "trend_score": _optional_nonnegative(item.get("trendingScore")),
                "source_url": url,
            })
            accepted += 1
        stats[source] = accepted
        if not rows:
            log.info("[Discovery] DexScreener 5m trending page returned no parseable Solana pairs")
    except Exception as exc:
        stats[source] = 0
        status = getattr(exc, "status", None)
        message = str(exc).lower()
        if status == 403 or "access_denied" in message:
            DEX_TRENDING_BACKOFF_UNTIL = time.monotonic() + DEX_TRENDING_BACKOFF_SECONDS
        elif status == 429 or "rate_limited" in message or "429" in message:
            DEX_TRENDING_BACKOFF_UNTIL = time.monotonic() + DEX_TRENDING_BACKOFF_SECONDS
        log.info("[Discovery] DexScreener 5m trending unavailable status=%s error=%s",
                 status if status is not None else "n/a", type(exc).__name__)


async def _load_geckoterminal_trending_5m(session, bucket, stats, feed_state=None):
    source = "geckoterminal_trending_5m"
    if not discovery_source_enabled(feed_state or {}, "dex_selection", source):
        stats[source] = "disabled"
        return
    try:
        raw = await _json(session, f"{GECKO_API}/networks/solana/trending_pools",
                          headers={"accept": "application/json"},
                          params={"duration": "5m", "page": "1", "include": "base_token"})
        rows = raw.get("data") or [] if isinstance(raw, dict) else []
        accepted = 0
        for rank, item in enumerate(rows, 1):
            attrs = item.get("attributes") or {}
            relationships = item.get("relationships") or {}
            base = ((relationships.get("base_token") or {}).get("data") or {}).get("id") or ""
            mint = str(base).removeprefix("solana_")
            if not MINT_RE.fullmatch(mint):
                continue
            txns = attrs.get("transactions") or {}
            m5 = txns.get("m5") or {}
            _remember(bucket, mint, source, {
                "discovery_lane": "trending_5m", "rank": rank,
                "pool": str(attrs.get("address") or "")[:128],
                "name": str(attrs.get("name") or "")[:120],
                "reserve_usd": _optional_nonnegative(attrs.get("reserve_in_usd")),
                "volume_5m_usd": _optional_nonnegative((attrs.get("volume_usd") or {}).get("m5")),
                "buys_5m": _optional_count(m5.get("buys")),
                "sells_5m": _optional_count(m5.get("sells")),
                "trend_duration": "5m",
            })
            accepted += 1
        stats[source] = accepted
    except Exception as exc:
        stats[source] = 0
        log.info("[Discovery] GeckoTerminal 5m trending unavailable (%s)", type(exc).__name__)


async def _load_telegram_rss(session, bucket, stats, feed_state=None):
    """Read only recent Telegram posts; old page items must never refresh candidates."""
    channels = _csv_env("SNIPER_DISCOVERY_TELEGRAM_CHANNELS", DEFAULT_TELEGRAM_CHANNELS)
    if not discovery_source_enabled(feed_state or {}, "telegram_social", "telegram_public"):
        stats["telegram_public"] = "disabled"
        for channel in channels:
            stats["telegram:" + channel] = "disabled"
        return
    now = datetime.now(timezone.utc)
    max_age = max(60, min(600, int(_num(os.getenv("SNIPER_TELEGRAM_MAX_POST_AGE_SECONDS"), 180))))
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,*/*",
    }

    async def load_channel(channel):
        switch = "SNIPER_SOURCE_TELEGRAM_" + re.sub(r"[^A-Z0-9]+", "_", channel.upper()).strip("_")
        if not _source_enabled(switch) or not discovery_source_enabled(feed_state or {}, "telegram_social", "telegram:" + channel):
            return channel, "disabled", 0
        source = "telegram:" + channel
        try:
            async with session.get(f"https://t.me/s/{quote(channel)}", headers=headers) as response:
                response.raise_for_status()
                body = await response.text()
            markers = list(re.finditer(r"""data-post=["']([^"']+/[0-9]+)["']""", body))
            hits = 0
            for index, marker in enumerate(markers):
                chunk_end = markers[index + 1].start() if index + 1 < len(markers) else len(body)
                chunk = body[marker.start():chunk_end]
                date_match = re.search(r"""<time[^>]+datetime=["']([^"']+)["']""", chunk)
                if not date_match:
                    continue
                try:
                    posted_at = datetime.fromisoformat(date_match.group(1).replace("Z", "+00:00"))
                    if posted_at.tzinfo is None:
                        posted_at = posted_at.replace(tzinfo=timezone.utc)
                    posted_at = posted_at.astimezone(timezone.utc)
                except (TypeError, ValueError):
                    continue
                age = (now - posted_at).total_seconds()
                if age < -10 or age > max_age:
                    continue
                message_key = marker.group(1)
                excerpt = re.sub(r"<[^>]+>", " ", chunk)
                excerpt = re.sub(r"\s+", " ", excerpt)[:400]
                for mint in set(MINT_RE.findall(chunk)):
                    _remember(bucket, mint, source, {
                        "link": f"https://t.me/{message_key}",
                        "excerpt": excerpt,
                        "telegram_message_id": message_key.rsplit("/", 1)[-1],
                        "source_message_at": posted_at.isoformat(),
                    })
                    hits += 1
            return channel, "ok", hits
        except Exception as exc:
            log.info("[Discovery] Telegram public channel=%s unavailable (%s)",
                     channel, type(exc).__name__)
            return channel, "error", 0

    # Fetch channels concurrently so later channels do not age behind serial requests.
    results = await asyncio.gather(*(load_channel(channel) for channel in channels))
    total = 0
    for channel, status, hits in results:
        stats["telegram:" + channel] = status if status != "ok" else hits
        total += hits
    stats["telegram_public"] = total


async def _load_gmgn_events(supabase_request, bucket, stats, feed_state=None):
    """Route every fresh GMGN Telegram signal into the unfiltered Telegram/Social source lane."""
    # The hot worker only revisits the recent recovery window; old messages
    # must not repeatedly refresh a candidate's last_seen_at.
    if not discovery_source_enabled(feed_state or {}, "telegram_social", "gmgn_telegram"):
        stats["gmgn_telegram"] = "disabled"
        stats["gmgn_unique_mints"] = 0
        return
    lookback_minutes = max(2, min(5, int(_num(os.getenv("SNIPER_GMGN_LOOKBACK_MINUTES"), 5))))
    cutoff = datetime.now(timezone.utc).timestamp() - lookback_minutes * 60
    try:
        count = 0
        unique_mints = set()
        rows = await supabase_request(
            "GET", "sniper_gmgn_signal_events",
            params={
                "select": "id,event_source,event_types,mint,source_name,source_message_at,received_at,metrics,telegram_message_id",
                "mint": "not.is.null",
                "received_at": "gte." + datetime.fromtimestamp(cutoff, timezone.utc).isoformat(),
                "order": "received_at.desc",
                "limit": "250",
            },
        )
        for event in rows if isinstance(rows, list) else []:
            mint = str(event.get("mint") or "").strip()
            if not MINT_RE.fullmatch(mint):
                continue
            source_at = event.get("source_message_at") or event.get("received_at")
            try:
                parsed_at = datetime.fromisoformat(str(source_at).replace("Z", "+00:00"))
                if parsed_at.tzinfo is None:
                    parsed_at = parsed_at.replace(tzinfo=timezone.utc)
                if parsed_at.timestamp() < cutoff:
                    continue
            except (TypeError, ValueError):
                continue
            event_types = [str(x).lower() for x in (event.get("event_types") or []) if str(x).strip()]
            metrics = event.get("metrics") if isinstance(event.get("metrics"), dict) else {}
            detail = {
                "event_id": event.get("id"),
                "event_types": event_types[:12],
                "source_name": str(event.get("source_name") or "GMGN Telegram")[:180],
                "source_message_at": str(source_at)[:64],
                "telegram_message_id": event.get("telegram_message_id"),
                "metrics": metrics,
            }
            # This alias is the routing contract consumed by the TELEGRAM / SOCIAL
            # Boost/Listing live lane. Do not gate it on Smart Money strategy toggles
            # or GMGN event categories: every fresh GMGN event with a valid mint
            # enters the same source lane. Keep gmgn_* tags for attribution/analytics.
            source_keys = {"telegram:gmgn", "gmgn_signal"}
            source_keys.update(
                "gmgn_" + re.sub(r"[^a-z0-9]+", "_", kind).strip("_")
                for kind in event_types
            )
            for source in source_keys:
                _remember(bucket, mint, source, detail)
            count += 1
            unique_mints.add(mint)
        stats["gmgn_telegram"] = count
        stats["gmgn_unique_mints"] = len(unique_mints)
    except Exception as exc:
        stats["gmgn_telegram"] = "error"
        log.warning("[Discovery] GMGN event import unavailable (%s)", type(exc).__name__)


def _gmgn_fallback_candidate(mint, source_row):
    details = source_row.get("details") or {}
    gmgn_details = [value for key, value in details.items() if key.startswith("gmgn_") and isinstance(value, dict)]
    gmgn_details.sort(key=lambda value: str(value.get("source_message_at") or ""), reverse=True)
    metrics = next((value.get("metrics") for value in gmgn_details if isinstance(value.get("metrics"), dict)), {})
    base = {
        "mint": mint, "token_name": None, "token_symbol": None, "pair_address": None,
        "dex_id": None, "quote_mint": None, "price_usd": None, "liquidity_usd": None,
        "volume_m5_usd": _optional_nonnegative(metrics.get("volume_5m_usd")),
        "volume_h1_usd": None, "buys_m5": None, "sells_m5": None,
        "change_m5_pct": _num(metrics.get("price_change_5m_pct"), None),
        "market_cap_usd": _num(metrics.get("market_cap_usd"), None),
        "source_keys": sorted(source_row.get("sources") or []),
        "source_details": details, "source_mentions": len(source_row.get("sources") or []),
    }
    # A fallback can contain real GMGN five-minute metrics, but not pair
    # liquidity. Explicit fields let SQL distinguish them from old clients'
    # fabricated fallback zeroes during a rolling deployment.
    base["market_observed_fields"] = [
        key for key in ("volume_m5_usd", "change_m5_pct") if base[key] is not None
    ]
    return base


def _best_pair(rows, mint):
    matches = []
    for pair in rows if isinstance(rows, list) else []:
        if str(pair.get("chainId") or "").lower() != "solana":
            continue
        base = pair.get("baseToken") or {}
        if str(base.get("address") or "") != mint:
            continue
        liquidity = _num((pair.get("liquidity") or {}).get("usd"))
        quote = pair.get("quoteToken") or {}
        is_sol = str(quote.get("address") or "") == WRAPPED_SOL or str(quote.get("symbol") or "").upper() == "SOL"
        matches.append((liquidity + (1e12 if is_sol else 0), pair))
    return max(matches, key=lambda x: x[0])[1] if matches else None


def _fresh_gecko_reserve_for_pair(source_details, pair_address, *, now=None, max_age_seconds=45):
    """Return Gecko reserve only for the exact selected pool and a recent observation."""
    if not isinstance(source_details, dict) or not pair_address:
        return None
    detail = source_details.get("geckoterminal_new_pools")
    if not isinstance(detail, dict):
        return None
    if str(detail.get("pool") or "").strip() != str(pair_address).strip():
        return None
    reserve = _optional_nonnegative(detail.get("reserve_usd"))
    if reserve is None:
        return None
    raw_observed_at = detail.get("last_observed_at") or detail.get("observed_at")
    if not isinstance(raw_observed_at, str) or not raw_observed_at.strip():
        return None
    try:
        observed_at = datetime.fromisoformat(raw_observed_at.replace("Z", "+00:00"))
        if observed_at.tzinfo is None:
            observed_at = observed_at.replace(tzinfo=timezone.utc)
        observed_at = observed_at.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None
    now = now or datetime.now(timezone.utc)
    age_seconds = (now - observed_at).total_seconds()
    if age_seconds < -5 or age_seconds > max(0, int(max_age_seconds)):
        return None
    return reserve, observed_at.isoformat()


def _best_sol_pair(rows, mint):
    matches = []
    for pair in rows if isinstance(rows, list) else []:
        if str(pair.get("chainId") or "").lower() != "solana":
            continue
        base = pair.get("baseToken") or {}
        if str(base.get("address") or "") != mint:
            continue
        quote = pair.get("quoteToken") or {}
        is_sol = str(quote.get("address") or "") == WRAPPED_SOL or str(quote.get("symbol") or "").upper() == "SOL"
        if not is_sol:
            continue
        liquidity = _num((pair.get("liquidity") or {}).get("usd"))
        matches.append((liquidity, pair))
    return max(matches, key=lambda x: x[0])[1] if matches else None


def prewarm_discovered_lp(rows):
    """Use existing enriched pair data, before the DB publishes entry candidates."""
    # Discovery is also used by the signer-free Smart Money shadow worker.
    # Read the same two arming flags without importing the signing stack.
    enabled_values = {"1", "true", "yes", "on"}
    if (os.getenv("SNIPER_LIVE_TRADING_ENABLED", "").strip().lower() not in enabled_values
            or os.getenv("SNIPER_LIVE_BUY_ENABLED", "true").strip().lower() not in enabled_values):
        return
    eligible = [row for row in rows if str(row.get("dex_id", "")).lower() in CONVENTIONAL_DEX and row.get("pair_address")]
    # GMGN/boost alerts first, then active pairs. A full warm queue never
    # displaces actual entries or adds to the existing request-rate budget.
    for row in sorted(eligible, key=lambda r: (
        any(k.startswith("gmgn_") for k in r.get("source_keys", ())),
        _num(r.get("buys_m5")), _num(r.get("liquidity_usd"))), reverse=True):
        LP_GUARD.prewarm(row["mint"], row["dex_id"], row["pair_address"])


async def _enrich_candidates(session, bucket, *, max_mints=MAX_MINTS, prewarm_lp=True):
    global DEX_SOURCE_BACKOFF_UNTIL
    # Prioritise event-driven GMGN candidates so a DexScreener 429 cannot starve them.
    gmgn_mints = [mint for mint, row in bucket.items() if any(key.startswith('gmgn_') for key in row.get('sources', set()))]
    gmgn_set = set(gmgn_mints)
    trending_mints = [
        mint for mint, row in bucket.items()
        if mint not in gmgn_set and any(key in {"dexscreener_trending_5m", "geckoterminal_trending_5m"}
                                        for key in row.get("sources", set()))
    ]
    priority_set = gmgn_set | set(trending_mints)
    other_mints = [mint for mint in bucket if mint not in priority_set]
    mints = (gmgn_mints + trending_mints + other_mints)[:max_mints]
    enriched = []
    if time.monotonic() < DEX_SOURCE_BACKOFF_UNTIL:
        enriched = [_gmgn_fallback_candidate(mint, bucket[mint]) for mint in gmgn_mints[:max_mints]]
        return enriched
    for offset in range(0, len(mints), 25):
        batch = mints[offset:offset + 25]
        try:
            rows = await _json(session, f"{DEX_API}/tokens/v1/solana/{','.join(batch)}")
        except Exception as exc:
            message = str(exc).lower()
            if "rate_limited" in message or "429" in message:
                DEX_SOURCE_BACKOFF_UNTIL = max(
                    DEX_SOURCE_BACKOFF_UNTIL,
                    time.monotonic() + DEX_SOURCE_BACKOFF_SECONDS,
                )
                log.warning(
                    "[Discovery] DexScreener enrichment rate-limited; pausing discovery source calls for %ss",
                    DEX_SOURCE_BACKOFF_SECONDS,
                )
                break
            log.info("[Discovery] DexScreener enrichment batch unavailable (%s)", type(exc).__name__)
            break
        batch_start = len(enriched)
        for mint in batch:
            pair = _best_pair(rows, mint)
            if not pair:
                if any(key.startswith('gmgn_') for key in bucket[mint]['sources']):
                    enriched.append(_gmgn_fallback_candidate(mint, bucket[mint]))
                continue
            base = pair.get("baseToken") or {}
            quote = pair.get("quoteToken") or {}
            volume = pair.get("volume") or {}
            txns = pair.get("txns") or {}
            m5 = txns.get("m5") or {}
            changes = pair.get("priceChange") or {}
            source_row = bucket[mint]
            details = source_row["details"]
            pair_address = str(pair.get("pairAddress") or "")[:128]
            liquidity = _optional_nonnegative((pair.get("liquidity") or {}).get("usd"))
            liquidity_observed_at = datetime.now(timezone.utc).isoformat() if liquidity is not None else None
            if liquidity is None:
                gecko_liquidity = _fresh_gecko_reserve_for_pair(details, pair_address)
                if gecko_liquidity is not None:
                    liquidity, liquidity_observed_at = gecko_liquidity
            enriched.append({
                "mint": mint,
                "token_name": str(base.get("name") or "")[:96],
                "token_symbol": str(base.get("symbol") or "")[:24],
                "pair_address": pair_address,
                "dex_id": str(pair.get("dexId") or "")[:48],
                "quote_mint": str(quote.get("address") or "")[:64],
                "price_usd": _num(pair.get("priceUsd"), None),
                "liquidity_usd": liquidity,
                "liquidity_observed_at": liquidity_observed_at,
                "volume_m5_usd": _optional_nonnegative(volume.get("m5")),
                "volume_h1_usd": _optional_nonnegative(volume.get("h1")),
                "buys_m5": _optional_count(m5.get("buys")),
                "sells_m5": _optional_count(m5.get("sells")),
                "change_m5_pct": _num(changes.get("m5"), None),
                "market_cap_usd": _num(pair.get("marketCap"), None),
                "source_keys": sorted(source_row["sources"]),
                "source_details": details,
                "source_mentions": len(source_row["sources"]),
            })
        if prewarm_lp:
            prewarm_discovered_lp(enriched[batch_start:])
    # Always persist fresh GMGN alerts even when DexScreener is rate-limited or has no pair yet.
    existing_mints = {row.get('mint') for row in enriched}
    for mint in mints:
        if mint not in existing_mints and any(key.startswith('gmgn_') for key in bucket[mint]['sources']):
            enriched.append(_gmgn_fallback_candidate(mint, bucket[mint]))
            existing_mints.add(mint)
    return enriched


async def _first_buy_enrichment_retry_worker(launch_enabled, supabase_request, feed_state):
    """Poll only the durable first-BUY retry queue; one bounded batch per sweep."""
    timeout = ClientTimeout(total=8, connect=4)
    headers = {"User-Agent": "ZombieCash-FirstBuyEnrichment/1.0", "accept": "application/json"}
    global DEX_SOURCE_BACKOFF_UNTIL
    db_retry_delay = 5.0
    db_retry_until = 0.0
    while True:
        if not launch_enabled.is_set() or feed_state.get("firstBuyOnlyEnabled") is not True:
            await asyncio.sleep(5)
            continue
        if not getattr(supabase_request, "db_available", lambda: True)():
            await asyncio.sleep(5)
            continue
        now_mono = time.monotonic()
        if now_mono < db_retry_until:
            await asyncio.sleep(min(5.0, db_retry_until - now_mono))
            continue
        if now_mono < DEX_SOURCE_BACKOFF_UNTIL:
            await asyncio.sleep(5)
            continue
        try:
            pending = await supabase_request("POST", "rpc/sniper_first_launch_enrichment_claim_batch", payload={"p_limit": 16})
            if isinstance(pending, list) and pending:
                bucket = {}
                for item in pending:
                    mint = str(item.get("mint") or "")
                    if MINT_RE.fullmatch(mint):
                        bucket[mint] = {"sources": set(), "details": {}}
                if bucket:
                    async with ClientSession(timeout=timeout, headers=headers) as session:
                        rows = await _enrich_candidates(session, bucket, max_mints=16, prewarm_lp=False)
                    by_mint = {row["mint"]: row for row in rows if row.get("pair_address")}
                    snapshots = []
                    for item in pending:
                        row = by_mint.get(item.get("mint"))
                        if not row:
                            continue
                        snapshots.append({
                            "mint": item["mint"], "signature": item["signature"],
                            "liquidity_usd": row.get("liquidity_usd"),
                            "market_cap_usd": row.get("market_cap_usd"),
                            "volume_m5_usd": row.get("volume_m5_usd"),
                            "buys_m5": row.get("buys_m5"), "sells_m5": row.get("sells_m5"),
                        })
                    if snapshots:
                        written = await supabase_request("POST", "rpc/sniper_first_launch_buy_snapshot_batch", payload={"p_rows": snapshots})
                        log.info("[First Launch] bounded enrichment claimed=%s snapshots=%s", len(pending), int(written or 0))
            db_retry_delay = 5.0
            db_retry_until = 0.0
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            message = str(exc).lower()
            if "429" in message or "rate_limited" in message:
                DEX_SOURCE_BACKOFF_UNTIL = max(DEX_SOURCE_BACKOFF_UNTIL, time.monotonic() + DEX_SOURCE_BACKOFF_SECONDS)
            if "supabase" in message or "timeout" in message:
                retry_for = db_retry_delay
                db_retry_delay = min(60.0, db_retry_delay * 2.0)
                db_retry_until = time.monotonic() + retry_for
                log.warning("[First Launch] database retry backoff=%ss error=%s", int(retry_for), type(exc).__name__)
                continue
            log.info("[First Launch] bounded retry sweep unavailable (%s)", type(exc).__name__)
        await asyncio.sleep(5)


def _dex_discovery_watch_priority(row, now=None):
    """Rank already-admitted DEX rows by freshness, independent demand, and depth."""
    now = now or datetime.now(timezone.utc)
    observed_at = row.get("observed_at") if isinstance(row, dict) else None
    try:
        stamp = datetime.fromisoformat(str(observed_at).replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        age_seconds = max(0.0, (now - stamp).total_seconds())
        fresh = age_seconds <= 180.0
    except (TypeError, ValueError, OverflowError):
        age_seconds = 1_000_000_000.0
        fresh = False
    buys = max(0, int(_num(row.get("buys_m5"))))
    sells = max(0, int(_num(row.get("sells_m5"))))
    liquidity = max(0.0, _num(row.get("liquidity_usd")))
    volume = max(0.0, _num(row.get("volume_h1_usd")))
    return (fresh, -age_seconds, buys - sells, buys, liquidity, volume)


def _rank_dex_discovery_watch_targets(rows, now=None):
    """Preserve SQL priority; refine locally only when optional market fields are present."""
    candidates = [
        row for row in (rows or [])
        if isinstance(row, dict)
        and str(row.get("source_key") or "") in {"dexscreener_active", "geckoterminal_new_pools", "dexscreener_trending_5m", "geckoterminal_trending_5m", "dexscreener_profiles_flow"}
        and row.get("mint")
    ]
    # The current RPC contract intentionally returns only mint/source_key.
    # Its SQL ordering is authoritative; refine locally only when a caller
    # supplies the market fields (tests/future RPC versions).
    market_fields = {"observed_at", "buys_m5", "sells_m5", "liquidity_usd", "volume_h1_usd"}
    if not any(market_fields.intersection(row) for row in candidates):
        return candidates
    return sorted(
        candidates,
        key=lambda row: _dex_discovery_watch_priority(row, now),
        reverse=True,
    )


def _rotate_dex_watch_targets(rows, feed_state):
    """Round-robin the bounded shortlist so repeatedly fresh top rows cannot starve deferred mints."""
    ranked = list(rows or [])
    if not ranked or not isinstance(feed_state, dict):
        return ranked
    cursor_mint = str(feed_state.get("_dexDiscoveryWatchCursorMint") or "")
    cursor_index = next(
        (index for index, row in enumerate(ranked)
         if isinstance(row, dict) and str(row.get("mint") or "") == cursor_mint),
        None,
    )
    if cursor_index is None:
        return ranked
    start = (cursor_index + 1) % len(ranked)
    return ranked[start:] + ranked[:start]


def _bounded_dex_watch_poll_delay(capture_policy, *, now_mono=None, now_ms=None):
    """Back off the watch-target RPC while its existing bounded admission is saturated."""
    now_mono = time.monotonic() if now_mono is None else float(now_mono)
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    for history in (_GMGN_SUBSCRIPTION_TIMES, _OTHER_SUBSCRIPTION_TIMES):
        while history and history[0] <= now_mono - DISCOVERY_SUBSCRIPTION_WINDOW_SECONDS:
            history.popleft()

    blocked_seconds = 0.0
    if len(_OTHER_SUBSCRIPTION_TIMES) >= 20:
        blocked_seconds = max(
            blocked_seconds,
            _OTHER_SUBSCRIPTION_TIMES[0] + DISCOVERY_SUBSCRIPTION_WINDOW_SECONDS - now_mono,
        )
    total = len(_GMGN_SUBSCRIPTION_TIMES) + len(_OTHER_SUBSCRIPTION_TIMES)
    if total >= DISCOVERY_SUBSCRIPTION_BATCH:
        oldest = min(
            history[0] for history in (_GMGN_SUBSCRIPTION_TIMES, _OTHER_SUBSCRIPTION_TIMES) if history
        )
        blocked_seconds = max(
            blocked_seconds,
            oldest + DISCOVERY_SUBSCRIPTION_WINDOW_SECONDS - now_mono,
        )

    active = getattr(capture_policy, "dex", {}) if capture_policy is not None else {}
    deadlines = [
        int(value[0]) for value in active.values()
        if isinstance(value, (tuple, list)) and value and _num(value[0], -1) >= now_ms
    ] if isinstance(active, dict) else []
    if len(deadlines) >= DEX_MAX_ACTIVE_MINTS:
        blocked_seconds = max(blocked_seconds, (min(deadlines) - now_ms) / 1000.0)

    # Preserve the normal poll cadence, but stop hammering the same RPC while
    # either the subscription window or the 12-mint raw-tape cap is full.
    return min(15.0, max(7.5, blocked_seconds))


def _queue_discovery_subscriptions(rows, dex_mint_queues, feed_state, shard_count, *, gmgn=False, capture_policy=None):
    """Admit ranked DEX tape targets under the existing bounded provider budget."""
    bounded = feed_state.get("firstBuyOnlyEnabled") is True
    if bounded and (gmgn or capture_policy is None or feed_state.get("dexLiveCaptureEnabled") is not True):
        return 0
    now_mono = time.monotonic()
    now_ms = int(time.time() * 1000)
    for mint, until in list(_DISCOVERY_SUBSCRIPTION_UNTIL.items()):
        if until <= now_mono:
            _DISCOVERY_SUBSCRIPTION_UNTIL.pop(mint, None)
    for history in (_GMGN_SUBSCRIPTION_TIMES, _OTHER_SUBSCRIPTION_TIMES):
        while history and history[0] <= now_mono - DISCOVERY_SUBSCRIPTION_WINDOW_SECONDS:
            history.popleft()
    history = _GMGN_SUBSCRIPTION_TIMES if gmgn else _OTHER_SUBSCRIPTION_TIMES
    # Normal mode retains 20 GMGN + 10 general subscriptions per 120s.
    # In first-buy-only mode GMGN does not subscribe, so bounded DEX may use
    # up to 20 of the same 30 global slots; the total provider budget is unchanged.
    per_source_cap = 20 if gmgn or bounded else 10
    per_sweep_cap = 4 if bounded else (6 if gmgn else DISCOVERY_SUBSCRIPTION_BATCH)
    candidates = _rank_dex_discovery_watch_targets(rows) if bounded else list(rows or [])
    queued = 0
    for index, row in enumerate(candidates):
        if not isinstance(row, dict):
            continue
        mint = str(row.get("mint") or "").strip()
        if not mint:
            continue
        if _DISCOVERY_SUBSCRIPTION_UNTIL.get(mint, 0) > now_mono:
            if bounded:
                feed_state["dexDiscoveryWatchAlreadySubscribed"] = int(feed_state.get("dexDiscoveryWatchAlreadySubscribed", 0)) + 1
            continue
        if queued >= per_sweep_cap:
            if bounded:
                feed_state["dexDiscoveryWatchDeferredSweepLimit"] = int(feed_state.get("dexDiscoveryWatchDeferredSweepLimit", 0)) + len(candidates) - index
            break
        if len(history) >= per_source_cap:
            if bounded:
                feed_state["dexDiscoveryWatchDeferredSourceQuota"] = int(feed_state.get("dexDiscoveryWatchDeferredSourceQuota", 0)) + len(candidates) - index
            break
        if len(_GMGN_SUBSCRIPTION_TIMES) + len(_OTHER_SUBSCRIPTION_TIMES) >= DISCOVERY_SUBSCRIPTION_BATCH:
            if bounded:
                feed_state["dexDiscoveryWatchDeferredGlobalQuota"] = int(feed_state.get("dexDiscoveryWatchDeferredGlobalQuota", 0)) + len(candidates) - index
            break
        if bounded:
            source = row.get("source_key")
            if source not in {"dexscreener_active", "geckoterminal_new_pools", "dexscreener_trending_5m", "geckoterminal_trending_5m", "dexscreener_profiles_flow"}:
                continue
            if not discovery_source_enabled(feed_state, "dex_selection", source):
                continue
            if not capture_policy.add_dex(mint, source):
                active = getattr(capture_policy, "dex", {})
                if isinstance(active, dict) and len(active) >= DEX_MAX_ACTIVE_MINTS:
                    feed_state["dexDiscoveryWatchDeferredActiveLimit"] = int(feed_state.get("dexDiscoveryWatchDeferredActiveLimit", 0)) + len(candidates) - index
                    break
                continue
        index = shrine_socket_shard_index(mint, shard_count)
        if enqueue_fresh_launch_mint(dex_mint_queues[index], mint, now_ms, feed_state):
            _DISCOVERY_SUBSCRIPTION_UNTIL[mint] = now_mono + (
                DEX_DISCOVERY_REWATCH_SECONDS if bounded else DISCOVERY_SUBSCRIPTION_TTL_SECONDS
            )
            history.append(now_mono)
            queued += 1
        elif bounded:
            # A failed queue insertion must not consume one of the 12 raw-tape slots.
            getattr(capture_policy, "dex", {}).pop(mint, None)
            feed_state["dexDiscoveryWatchQueueRejected"] = int(feed_state.get("dexDiscoveryWatchQueueRejected", 0)) + 1
    if bounded:
        active = getattr(capture_policy, "dex", {})
        feed_state["dexDiscoveryWatchActiveMints"] = len(active) if isinstance(active, dict) else 0
        feed_state["dexDiscoveryWatchSourceWindowUsed"] = len(history)
    return queued


def _gmgn_event_key(source_row):
    details = source_row.get("details") or {}
    return tuple(sorted({str(value.get("event_id")) for key, value in details.items()
                         if key.startswith("gmgn_") and isinstance(value, dict) and value.get("event_id") is not None}))


async def _gmgn_fast_worker(launch_enabled, supabase_request, dex_mint_queues, feed_state, *, shard_count):
    """Observe new channel alerts before slow enrichment; keep requests bounded."""
    seen = {}
    fallback_seen = {}
    retry_at = {}
    timeout = ClientTimeout(total=8, connect=4)
    headers = {"User-Agent": "ZombieCash-SocialDiscovery/1.0", "accept": "application/json"}
    while True:
        started = time.monotonic()
        if not launch_enabled.is_set() or not getattr(supabase_request, "db_available", lambda: True)():
            await asyncio.sleep(GMGN_FAST_POLL_SECONDS)
            continue
        if not _source_enabled("GMGN_TG_ENABLED", True) or not discovery_source_enabled(feed_state, "telegram_social", "gmgn_telegram"):
            feed_state["gmgnFastStatus"] = "disabled"
            await asyncio.sleep(GMGN_FAST_POLL_SECONDS)
            continue
        try:
            bucket, stats = {}, {}
            await _load_gmgn_events(supabase_request, bucket, stats, feed_state)
            now = time.monotonic()
            for cache in (seen, fallback_seen, retry_at):
                for key, until in list(cache.items()):
                    if until <= now:
                        cache.pop(key, None)
            # Observe eligible-source alerts immediately, before DEX HTTP or database writes.
            queued = _queue_discovery_subscriptions(
                ({"mint": mint} for mint in bucket), dex_mint_queues, feed_state, shard_count, gmgn=True)
            selected = {}
            for mint, source in bucket.items():
                key = (mint, _gmgn_event_key(source))
                if key in seen or retry_at.get(mint, 0) > now:
                    continue
                # During a provider backoff, persist each new alert once (fail-closed).
                if now < DEX_SOURCE_BACKOFF_UNTIL and key in fallback_seen:
                    continue
                selected[mint] = source
                if len(selected) >= GMGN_FAST_MAX_MINTS:
                    break
            if selected:
                async with ClientSession(timeout=timeout, headers=headers) as session:
                    rows = await _enrich_candidates(session, selected, max_mints=GMGN_FAST_MAX_MINTS)
                rows_to_store = []
                for row in rows:
                    mint = row["mint"]
                    key = (mint, _gmgn_event_key(selected[mint]))
                    retry_at[mint] = now + GMGN_RETRY_SECONDS
                    if row.get("pair_address") or key not in fallback_seen:
                        rows_to_store.append(row)
                if rows_to_store:
                    stored = await _persist_discovery_batch(supabase_request, rows_to_store)
                    for row in rows_to_store:
                        mint = row["mint"]
                        key = (mint, _gmgn_event_key(selected[mint]))
                        if row.get("pair_address"):
                            seen[key] = now + 600
                        else:
                            fallback_seen[key] = now + 600
                else:
                    stored = 0
            else:
                rows_to_store, stored = [], 0
            feed_state["gmgnFastStatus"] = "collecting" if stats.get("gmgn_telegram") != "error" else "unavailable"
            feed_state["gmgnFastLastAt"] = int(time.time() * 1000)
            feed_state["gmgnFastMetrics"] = {**stats, "alerts": len(bucket), "new_subscriptions": queued,
                "stored": int(stored or 0) if isinstance(stored, (int, float)) else len(rows_to_store), "market_pairs": sum(bool(row.get("pair_address")) for row in rows_to_store)}
            if queued or rows_to_store:
                log.info("[Discovery GMGN] alerts=%s queued=%s stored=%s pairs=%s",
                         len(bucket), queued, len(rows_to_store), feed_state["gmgnFastMetrics"]["market_pairs"])
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            feed_state["gmgnFastStatus"] = "unavailable"
            log.info("[Discovery GMGN] Fast sweep unavailable (%s)", type(exc).__name__)
        await asyncio.sleep(max(1, GMGN_FAST_POLL_SECONDS - (time.monotonic() - started)))


async def _bounded_dex_watch_worker(launch_enabled, supabase_request, dex_mint_queues,
                                    feed_state, *, shard_count, capture_policy):
    """Watch ranked DB-approved targets and back off while bounded admission is saturated."""
    if capture_policy is None:
        return
    from supabase_priority import priority_context
    wake = feed_state.setdefault("_dexDiscoveryWatchWake", asyncio.Event())
    last_log_at = 0.0
    while True:
        wait_seconds = 7.5
        if (launch_enabled.is_set() and feed_state.get("firstBuyOnlyEnabled") is True
                and feed_state.get("dexLiveCaptureEnabled") is True
                and discovery_source_enabled(feed_state, "dex_selection")
                and getattr(supabase_request, "db_available", lambda: True)()
                and getattr(supabase_request, "market_storage_available", lambda: True)()):
            try:
                from sniper_execution import live_buy_enabled, live_execution_enabled, live_execution_ready
                if live_buy_enabled() and live_execution_enabled() and live_execution_ready():
                    async with priority_context("buy_low"):
                        value = await supabase_request("POST", "rpc/sniper_live_dex_discovery_watch_targets", payload={})
                    queued = 0
                    if isinstance(value, list):
                        ranked = _rank_dex_discovery_watch_targets(value)
                        rotated = _rotate_dex_watch_targets(ranked, feed_state)
                        shortlist = rotated[:DEX_DISCOVERY_WATCH_SHORTLIST]
                        now_before_admission = time.monotonic()
                        previously_subscribed = {
                            mint for mint, until in _DISCOVERY_SUBSCRIPTION_UNTIL.items()
                            if until > now_before_admission
                        }
                        queued = _queue_discovery_subscriptions(
                            shortlist, dex_mint_queues, feed_state,
                            shard_count, capture_policy=capture_policy,
                        )
                        newly_subscribed = [
                            str(row.get("mint") or "") for row in shortlist
                            if isinstance(row, dict)
                            and str(row.get("mint") or "") not in previously_subscribed
                            and _DISCOVERY_SUBSCRIPTION_UNTIL.get(str(row.get("mint") or ""), 0) > time.monotonic()
                        ]
                        if newly_subscribed:
                            feed_state["_dexDiscoveryWatchCursorMint"] = newly_subscribed[-1]
                        feed_state["dexDiscoveryWatchQueued"] = queued
                        feed_state["discoverySubscriptionsQueued"] = queued
                        feed_state["dexDiscoveryWatchTargets"] = len(value)
                        feed_state["dexDiscoveryWatchRanked"] = len(ranked)
                        feed_state["dexDiscoveryWatchQueueDepth"] = sum(
                            queue.qsize() for queue in dex_mint_queues if queue is not None
                        )
                        if queued:
                            feed_state["dexDiscoveryWatchQueuedTotal"] = int(feed_state.get("dexDiscoveryWatchQueuedTotal", 0)) + queued
                    wait_seconds = _bounded_dex_watch_poll_delay(capture_policy)
                    feed_state["dexDiscoveryWatchNextPollSeconds"] = round(wait_seconds, 2)
                    now_mono = time.monotonic()
                    if now_mono - last_log_at >= 30.0:
                        log.info(
                            "[Discovery] bounded DEX watch targets=%s ranked=%s queued=%s active=%s source_window=%s queue_depth=%s deferred_quota=%s deferred_active=%s next_poll_s=%.1f",
                            feed_state.get("dexDiscoveryWatchTargets", 0),
                            feed_state.get("dexDiscoveryWatchRanked", 0),
                            queued,
                            feed_state.get("dexDiscoveryWatchActiveMints", 0),
                            feed_state.get("dexDiscoveryWatchSourceWindowUsed", 0),
                            feed_state.get("dexDiscoveryWatchQueueDepth", 0),
                            int(feed_state.get("dexDiscoveryWatchDeferredSourceQuota", 0))
                            + int(feed_state.get("dexDiscoveryWatchDeferredGlobalQuota", 0)),
                            int(feed_state.get("dexDiscoveryWatchDeferredActiveLimit", 0)),
                            wait_seconds,
                        )
                        last_log_at = now_mono
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                wait_seconds = 15.0
                log.warning("[Discovery] bounded DEX watch admission unavailable (%s); retry_s=%.1f",
                            type(exc).__name__, wait_seconds)
        # Preserve the existing 5s minimum between DB polls; new Discovery
        # writes wake the second half of the wait, while saturation backs off to 15s.
        await asyncio.sleep(5.0)
        try:
            await asyncio.wait_for(wake.wait(), timeout=max(0.01, wait_seconds - 5.0))
        except asyncio.TimeoutError:
            pass
        wake.clear()


async def social_discovery_worker(launch_enabled, supabase_request, dex_mint_queues, feed_state, *, shard_count=2, capture_policy=None):
    tasks = [
        asyncio.create_task(_gmgn_fast_worker(launch_enabled, supabase_request, dex_mint_queues, feed_state, shard_count=shard_count)),
        asyncio.create_task(_general_discovery_worker(launch_enabled, supabase_request, dex_mint_queues, feed_state, shard_count=shard_count, capture_policy=capture_policy)),
        asyncio.create_task(_first_buy_enrichment_retry_worker(launch_enabled, supabase_request, feed_state)),
        asyncio.create_task(_bounded_dex_watch_worker(launch_enabled, supabase_request, dex_mint_queues, feed_state,
                                                      shard_count=shard_count, capture_policy=capture_policy)),
    ]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _general_discovery_worker(launch_enabled, supabase_request, dex_mint_queues,
                                  feed_state, *, shard_count=2, capture_policy=None):
    """Collect fresh Boost / Listing events; execution is handled by the dedicated Live lane."""
    timeout = ClientTimeout(total=22, connect=6)
    headers = {"User-Agent": "ZombieCash-SocialDiscovery/1.0", "accept": "application/json"}
    log.info("[Discovery] Boost / Listing fast collector scheduled (poll=%ss)", POLL_SECONDS)
    while True:
        if not launch_enabled.is_set():
            feed_state["discoveryStatus"] = "waiting_for_sniper_opt_in"
            try:
                await asyncio.wait_for(launch_enabled.wait(), timeout=10)
            except asyncio.TimeoutError:
                continue
        if not getattr(supabase_request, "db_available", lambda: True)():
            feed_state["discoveryStatus"] = "paused_database_unavailable"
            await asyncio.sleep(15)
            continue
        try:
            bucket = {}
            stats = {}
            async with ClientSession(timeout=timeout, headers=headers) as session:
                source_tasks = []
                if _source_enabled("SNIPER_SOURCE_DEXSCREENER", True) and discovery_source_enabled(feed_state, "boost_listing"):
                    source_tasks.append(_load_dex_sources(session, bucket, stats, feed_state))
                else:
                    for key in ("dex_latest_boost", "dex_top_boost", "dex_latest_ads"):
                        stats[key] = "disabled"
                if (_source_enabled("SNIPER_SOURCE_DEXSCREENER", True)
                        and ((_source_enabled("SNIPER_SOURCE_DEXSCREENER_ACTIVE", True)
                              and discovery_source_enabled(feed_state, "dex_selection", "dexscreener_active"))
                             or discovery_source_enabled(feed_state, "dex_selection", "dexscreener_profiles_flow"))
                        and (feed_state.get("firstBuyOnlyEnabled") is not True
                             or feed_state.get("dexLiveCaptureEnabled") is True)):
                    source_tasks.append(_load_dexscreener_active(session, bucket, stats, feed_state))
                else:
                    stats["dexscreener_active"] = "disabled"
                if (_source_enabled("SNIPER_SOURCE_DEXSCREENER", True)
                        and discovery_source_enabled(feed_state, "dex_selection", "dexscreener_trending_5m")
                        and (feed_state.get("firstBuyOnlyEnabled") is not True or feed_state.get("dexLiveCaptureEnabled") is True)):
                    source_tasks.append(_load_dexscreener_trending_5m(session, bucket, stats, feed_state))
                else:
                    stats["dexscreener_trending_5m"] = "disabled"
                if (_source_enabled("SNIPER_SOURCE_GECKOTERMINAL", True)
                        and discovery_source_enabled(feed_state, "dex_selection", "geckoterminal_trending_5m")
                        and (feed_state.get("firstBuyOnlyEnabled") is not True or feed_state.get("dexLiveCaptureEnabled") is True)):
                    source_tasks.append(_load_geckoterminal_trending_5m(session, bucket, stats, feed_state))
                else:
                    stats["geckoterminal_trending_5m"] = "disabled"
                if _source_enabled("SNIPER_SOURCE_TELEGRAM_PUBLIC", True) and discovery_source_enabled(feed_state, "telegram_social", "telegram_public"):
                    source_tasks.append(_load_telegram_rss(session, bucket, stats, feed_state))
                else:
                    stats["telegram_public"] = "disabled"
                if _source_enabled("SNIPER_SOURCE_GECKOTERMINAL", True) and discovery_source_enabled(feed_state, "dex_selection", "geckoterminal_new_pools") and (feed_state.get("firstBuyOnlyEnabled") is not True or feed_state.get("dexLiveCaptureEnabled") is True):
                    source_tasks.append(_load_gecko_new_pools(session, bucket, stats, feed_state))
                else:
                    stats["geckoterminal_new_pools"] = "disabled"
                if source_tasks:
                    await asyncio.gather(*source_tasks)
                fast_stats = feed_state.get("gmgnFastMetrics") or {}
                stats["gmgn_telegram"] = fast_stats.get("gmgn_telegram", feed_state.get("gmgnFastStatus", "starting"))
                stats["gmgn_unique_mints"] = fast_stats.get("gmgn_unique_mints", 0)
                rows = await _enrich_candidates(session, bucket)
            if rows:
                stored = await _persist_discovery_batch(supabase_request, rows)
                now_ms = int(time.time() * 1000)
                ranked_rows = sorted(rows, key=lambda item: (
                    _num(item.get("liquidity_usd")), _num(item.get("volume_h1_usd")),
                    int(item.get("buys_m5") or 0), len(item.get("source_keys") or [])), reverse=True)
                if feed_state.get("firstBuyOnlyEnabled") is True:
                    wake = feed_state.get("_dexDiscoveryWatchWake")
                    if isinstance(wake, asyncio.Event):
                        wake.set()
                    queued = int(feed_state.get("dexDiscoveryWatchQueued", 0))  # bounded worker owns DEX subscriptions
                else:
                    queued = _queue_discovery_subscriptions(ranked_rows, dex_mint_queues, feed_state, shard_count)
                feed_state["discoveryStatus"] = "shadow_collecting"
                feed_state["discoveryLastAt"] = now_ms
                feed_state["discoverySources"] = stats
                feed_state["discoveryMintsSeen"] = len(bucket)
                feed_state["discoveryCandidatesStored"] = int(stored or 0) if isinstance(stored, (int, float)) else len(rows)
                feed_state["discoverySubscriptionsQueued"] = queued
                feed_state["discoveryMetricsUpdated"] = int(stored or 0) if isinstance(stored, (int, float)) else stored
                log.info("[Discovery] Shadow sweep sources=%s mints=%s enriched=%s queued=%s",
                         len(stats), len(bucket), len(rows), queued)
            else:
                feed_state["discoveryStatus"] = "no_enriched_candidates"
                feed_state["discoverySources"] = stats
                feed_state["discoveryMintsSeen"] = len(bucket)
                log.info("[Discovery] Shadow sweep no enriched candidates; source_mints=%s", len(bucket))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            feed_state["discoveryStatus"] = "error"
            feed_state["discoveryLastError"] = type(exc).__name__
            log.warning("[Discovery] Shadow sweep failed (%s)", type(exc).__name__)
        # Smart Money collection, scoring and paper positions are owned by the Neon workers.
        # Do not call the legacy Supabase refresh RPC from the shared Discovery worker.
        feed_state["smartMoneyStatus"] = (
            feed_state.get("smartMoneyShadowStatus")
            or feed_state.get("smartMoneyIngestionStatus")
            or "neon_worker_managed"
        )
        await asyncio.sleep(POLL_SECONDS)


async def _discovery_pair_prices(session, mints):
    prices = {}
    unique = list(dict.fromkeys(str(m) for m in mints if MINT_RE.fullmatch(str(m or ""))))
    for offset in range(0, len(unique), 25):
        batch = unique[offset:offset + 25]
        try:
            rows = await _json(session, f"{DEX_API}/tokens/v1/solana/{','.join(batch)}")
        except Exception as exc:
            log.info("[Discovery Paper] price batch unavailable (%s)", type(exc).__name__)
            continue
        batch_start = len(enriched)
        for mint in batch:
            pair = _best_pair(rows, mint)
            if not pair:
                continue
            price = _num(pair.get("priceNative"))
            if price > 0:
                prices[mint] = {
                    "price_sol": price,
                    "price_usd": _num(pair.get("priceUsd")),
                    "liquidity_usd": _num((pair.get("liquidity") or {}).get("usd")),
                    "volume_h1_usd": _num((pair.get("volume") or {}).get("h1")),
                    "buys_m5": int(_num(((pair.get("txns") or {}).get("m5") or {}).get("buys"))),
                    "sells_m5": int(_num(((pair.get("txns") or {}).get("m5") or {}).get("sells"))),
                    "change_m5_pct": _num((pair.get("priceChange") or {}).get("m5")),
                    "pair_address": str(pair.get("pairAddress") or "")[:128],
                }
    return prices


def _discovery_paper_candidate_is_fresh(candidate, *, now=None, max_age_seconds=180):
    """Reject missing, malformed, future-dated, and stale candidate snapshots."""
    last_seen = str((candidate or {}).get("last_seen_at") or "")
    if not last_seen:
        return False
    try:
        observed_at = datetime.fromisoformat(last_seen.replace("Z", "+00:00"))
        if observed_at.tzinfo is None:
            observed_at = observed_at.replace(tzinfo=timezone.utc)
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        age = (current.astimezone(timezone.utc) - observed_at.astimezone(timezone.utc)).total_seconds()
    except (TypeError, ValueError):
        return False
    return -10 <= age <= max_age_seconds


def _discovery_paper_exit_reason(pnl_pct, take_profit_pct, stop_loss_pct):
    """Return a paper-only exit label using net PnL after simulated fees."""
    if pnl_pct >= take_profit_pct:
        return "target"
    if pnl_pct <= -stop_loss_pct:
        return "stop"
    return None


def _discovery_paper_entry_slots(max_open_positions, open_positions_count, snapshot_refreshed):
    """Allow new Paper entries only during a successful candidate snapshot cycle."""
    if not snapshot_refreshed:
        return 0
    maximum = max(1, min(6, int(_num(max_open_positions, 6))))
    opened = max(0, int(_num(open_positions_count)))
    return max(0, maximum - opened)


def _discovery_paper_mint_can_enter(mint, open_mints, closed_mints_this_sweep):
    """Prevent duplicate or immediate same-sweep re-entry after a Paper exit."""
    return mint not in open_mints and mint not in closed_mints_this_sweep


async def discovery_paper_worker(supabase_request):
    """Paper-only Discovery engine: monitor positions every 30s, refresh candidates every 120s."""
    timeout = ClientTimeout(total=18, connect=5)
    position_poll_seconds = max(15, min(60, int(_num(os.getenv("SNIPER_DISCOVERY_PAPER_POSITION_POLL_SECONDS"), 30))))
    candidate_poll_seconds = max(60, min(300, int(_num(os.getenv("SNIPER_DISCOVERY_PAPER_CANDIDATE_POLL_SECONDS"), 120))))
    next_candidate_refresh = 0.0
    cached_candidates = {}
    cached_candidate_prices = {}
    log.info(
        "[Discovery Paper] worker started (positions_poll=%ss candidates_poll=%ss source=Shadow C)",
        position_poll_seconds, candidate_poll_seconds,
    )
    while True:
        try:
            if not getattr(supabase_request, "db_available", lambda: True)():
                await asyncio.sleep(15)
                continue
            snapshots = await supabase_request(
                "POST", "rpc/sniper_discovery_paper_positions_snapshot", payload={}
            )
            snapshots = snapshots if isinstance(snapshots, list) else []
            active = [x for x in snapshots if x.get("enabled") is True]
            if not active:
                # No enabled Discovery user: avoid expensive candidate RPC.
                cached_candidates.clear()
                cached_candidate_prices.clear()
                next_candidate_refresh = 0.0
                await asyncio.sleep(position_poll_seconds)
                continue
            now_mono = time.monotonic()
            candidate_snapshot_refreshed = False
            if now_mono >= next_candidate_refresh:
                try:
                    candidate_snapshots = await supabase_request(
                        "POST", "rpc/sniper_discovery_paper_snapshot", payload={}
                    )
                    candidate_snapshots = candidate_snapshots if isinstance(candidate_snapshots, list) else []
                    cached_candidates = {
                        int(row["telegram_id"]): (row.get("eligible_candidates") or [])
                        for row in candidate_snapshots
                        if row.get("enabled") is True and row.get("telegram_id") is not None
                    }
                    candidate_mints = list(dict.fromkeys(
                        str(candidate.get("mint"))
                        for rows in cached_candidates.values()
                        for candidate in rows if candidate.get("mint")
                    ))
                    async with ClientSession(
                        timeout=timeout,
                        headers={"User-Agent": "ZombieCash-DiscoveryPaper/1.0", "accept": "application/json"},
                    ) as candidate_session:
                        cached_candidate_prices = await _discovery_pair_prices(candidate_session, candidate_mints)
                    next_candidate_refresh = time.monotonic() + candidate_poll_seconds
                    candidate_snapshot_refreshed = True
                    log.info("[Discovery Paper] candidate snapshot refreshed users=%s cadence=%ss",
                             len(cached_candidates), candidate_poll_seconds)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if any(marker in str(exc).lower() for marker in ("supabase network backoff active", "supabase timeout backoff active", "supabase temporarily unavailable")):
                        log.debug("[Discovery Paper] candidate snapshot paused by shared Supabase circuit breaker")
                        await asyncio.sleep(60.0)
                        continue
                    # Keep the last snapshot, but every candidate still passes its own 180s freshness check.
                    next_candidate_refresh = time.monotonic() + min(30, candidate_poll_seconds)
                    log.warning("[Discovery Paper] candidate snapshot failed (%s)", type(exc).__name__)

            if active:
                async with ClientSession(
                    timeout=timeout,
                    headers={"User-Agent": "ZombieCash-DiscoveryPaper/1.0", "accept": "application/json"},
                ) as session:
                    for settings in active:
                        try:
                            telegram_id = int(settings["telegram_id"])
                            opened = settings.get("open_positions") or []
                            candidates = cached_candidates.get(telegram_id, [])
                            if not isinstance(opened, list):
                                opened = []
                            if not isinstance(candidates, list):
                                candidates = []
                            by_mint = {str(x.get("mint")): x for x in candidates if x.get("mint")}
                            open_mints = {str(x.get("mint")) for x in opened if x.get("mint")}
                            # Only open positions are price-checked on the fast path.
                            prices = await _discovery_pair_prices(session, list(open_mints))
                            fee_rate = min(0.05, max(0.0, _num(settings.get("paper_fee_bps"), 100) / 10000))
                            network_fee = max(0.0, _num(settings.get("paper_network_fee_sol"), 0.00005))
                            take_profit = max(0.1, _num(settings.get("take_profit_pct"), 10))
                            stop_loss = max(0.1, _num(settings.get("stop_loss_pct"), 50))

                            closed_mints_this_sweep = set()
                            for position in opened:
                                mint = str(position.get("mint") or "")
                                mark = prices.get(mint)
                                if not mark:
                                    # Never close or overwrite PnL using a missing/stale quote.
                                    continue
                                price = mark["price_sol"]
                                quantity = _num(position.get("token_quantity"))
                                invested = _num(position.get("buy_amount_sol"))
                                if price <= 0 or quantity <= 0 or invested <= 0:
                                    continue
                                net_sale = quantity * price * (1.0 - fee_rate) - network_fee
                                pnl = net_sale - invested
                                pnl_pct = pnl / invested * 100.0
                                reason = _discovery_paper_exit_reason(pnl_pct, take_profit, stop_loss)
                                updated_at = datetime.now(timezone.utc).isoformat()
                                patch = {
                                    "last_price_sol": price, "net_pnl_sol": pnl,
                                    "net_pnl_pct": pnl_pct, "last_metrics": mark,
                                    "updated_at": updated_at,
                                }
                                if reason:
                                    patch.update({
                                        "status": "closed", "exit_reason": reason,
                                        "closed_at": updated_at,
                                    })
                                await supabase_request(
                                    "PATCH", "sniper_discovery_paper_positions",
                                    params={"id": f"eq.{position['id']}", "status": "eq.open"},
                                    payload=patch,
                                )
                                if reason:
                                    open_mints.discard(mint)
                                    closed_mints_this_sweep.add(mint)
                                    log.info("[Discovery Paper] exit user=%s mint=%s reason=%s pnl_pct=%.2f",
                                             telegram_id, mint, reason, pnl_pct)

                            # New entries are considered only on the slower candidate refresh cadence.
                            max_open = max(1, min(6, int(_num(settings.get("max_open_positions"), 6))))
                            amount = max(0.0001, min(0.002, _num(settings.get("buy_amount_sol"), 0.002)))
                            # Cached candidates may monitor existing positions, but may only
                            # create new entries on a successfully refreshed candidate snapshot.
                            # This prevents a just-closed mint from re-entering on the old cache.
                            slots = _discovery_paper_entry_slots(
                                max_open, len(open_mints), candidate_snapshot_refreshed
                            )
                            now = datetime.now(timezone.utc).isoformat()
                            for mint, candidate in by_mint.items():
                                if slots <= 0:
                                    break
                                if not _discovery_paper_mint_can_enter(
                                    mint, open_mints, closed_mints_this_sweep
                                ):
                                    continue
                                if not _discovery_paper_candidate_is_fresh(candidate):
                                    continue
                                mark = cached_candidate_prices.get(mint)
                                if not mark:
                                    continue
                                entry = mark["price_sol"]
                                if entry <= 0:
                                    continue
                                quantity = amount * (1.0 - fee_rate) / entry
                                row = {
                                    "telegram_id": telegram_id, "mint": mint,
                                    "token_symbol": candidate.get("token_symbol"),
                                    "token_name": candidate.get("token_name"),
                                    "buy_amount_sol": amount, "entry_price_sol": entry,
                                    "last_price_sol": entry, "token_quantity": quantity,
                                    "net_pnl_sol": 0, "net_pnl_pct": 0, "status": "open",
                                    "source_keys": candidate.get("source_keys") or [],
                                    "entry_metrics": candidate, "last_metrics": mark,
                                    "opened_at": now, "updated_at": now,
                                }
                                try:
                                    await supabase_request(
                                        "POST", "sniper_discovery_paper_positions", payload=row
                                    )
                                    open_mints.add(mint)
                                    slots -= 1
                                    log.info("[Discovery Paper] entry user=%s mint=%s symbol=%s amount=%.4f SOL",
                                             telegram_id, mint, candidate.get("token_symbol"), amount)
                                except Exception as exc:
                                    # The partial unique index remains the final duplicate-entry guard.
                                    log.info("[Discovery Paper] entry skipped mint=%s (%s)",
                                             mint, type(exc).__name__)
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            log.warning("[Discovery Paper] user sweep failed (%s)", type(exc).__name__)
            await asyncio.sleep(position_poll_seconds)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if any(marker in str(exc).lower() for marker in ("supabase network backoff active", "supabase timeout backoff active", "supabase temporarily unavailable")):
                log.debug("[Discovery Paper] sweep paused by shared Supabase circuit breaker")
                await asyncio.sleep(60.0)
                continue
            log.warning("[Discovery Paper] sweep failed (%s)", type(exc).__name__)
            await asyncio.sleep(min(60, position_poll_seconds))
