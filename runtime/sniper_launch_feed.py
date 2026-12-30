from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import time
from urllib.parse import urlencode

from aiohttp import ClientSession, ClientTimeout, WSMsgType, web
from supabase_priority import priority_context
from helius_standard_ws import helius_trade_worker
from publicnode_yellowstone_feed import publicnode_yellowstone_shadow_worker
from pre_launch_shredstream import (
    SHRINE_LAUNCHPAD_CREATE_PROGRAMS,
    pre_launch_shredstream_worker,
    pre_launch_confirmation_worker,
)
from sniper_paper_price_feed import live_price_mark_worker, paper_price_mark_worker, normalize_trade_feed_paper_mark, _save_live_price_mark
from sniper_live_lifecycle import live_fill_reconciliation_worker
from sniper_live_engine import live_entry_worker, live_exit_worker, parked_position_recovery_worker, first_launch_event_worker, zombcash_repeat_buy_worker, pre_launch_entry_worker
from bitquery_candidate_metrics import bitquery_candidate_metrics_worker
from sniper_lp_guard import LP_GUARD
from sniper_execution import (
    live_buy_enabled, live_execution_enabled, live_execution_ready,
    fetch_signature_status, fetch_confirmed_transaction,
    probe_read_rpc_providers, _solana_rpc_call,
)
from pre_launch_entry import PreLaunchCreate, build_source_attribution
from shrine_trade_feed import SHRINE_SOCKET_SHARDS, ShrineMetadataGate, provider_retry_after_seconds, aggregate_shrine_feed_states, enqueue_fresh_launch_mint, paper_position_subscription_worker, shrine_socket_shard_index, shrine_trade_worker
from sniper_discovery_feed import discovery_paper_worker, social_discovery_worker, discovery_source_enabled, discovery_source_settings_worker, _enrich_candidates
from sniper_signal_capture import SignalCapturePolicy, wake_exit_for_persisted_sells


PRE_LAUNCH_FREE_QUEUE_MAXSIZE = 128
PRE_LAUNCH_FREE_HANDLER_TIMEOUT_SECONDS = 4.0
PRE_LAUNCH_FRESHNESS_MS = 30_000
PRE_LAUNCH_DEDUP_MAX = 2048
PRE_LAUNCH_ADMISSION_TTL = 2.0


def _pre_launch_curve_address(launch):
    """Return only an actual Base58 curve/pool address, never a provider route label."""
    if not isinstance(launch, dict):
        return ""
    for value in (
        launch.get("bondingCurve"),
        launch.get("bonding_curve"),
        launch.get("pool"),
    ):
        candidate = str(value or "").strip()
        if re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{32,44}", candidate):
            return candidate
    # Providers such as PumpPortal may put the route label ("pump"/"raydium")
    # in the pool field. That is not an on-chain address and must not be used
    # as a bonding-curve proof; the verifier derives the canonical PDA from mint.
    return ""


SHRINE_ADVANCED_CREATE_PROTOCOLS = frozenset({
    "PUMPFUN", "PUMPFUN_MAYHEM", "BONK", "STONKFUN", "METEORA_DBC",
})


def normalize_shrine_advanced_create_event(payload, now_ms=None):
    """Convert Shrine's transaction-level CREATE event into the guarded Pre-Launch envelope."""
    if not isinstance(payload, dict) or str(payload.get("action") or "").lower() != "create":
        return None
    protocol = str(payload.get("protocol") or "").strip().upper()
    if protocol not in SHRINE_ADVANCED_CREATE_PROTOCOLS:
        return None
    mint = str(payload.get("mint") or "").strip()
    signature = str(payload.get("signature") or "").strip()
    pool = str(payload.get("pool") or "").strip()
    creator = str(payload.get("creator") or "").strip()
    quote_mint = str(payload.get("quoteMint") or "").strip()
    slot = payload.get("block")
    timestamp = payload.get("timestamp")
    if (not re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{32,44}", mint)
            or not re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{80,100}", signature)
            or not re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{32,44}", pool)
            or not re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{32,44}", quote_mint)
            or type(slot) is not int or slot <= 0):
        return None
    try:
        timestamp = float(timestamp)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(timestamp) or timestamp <= 0:
        return None
    event_ms = int(timestamp * 1000 if timestamp < 1_000_000_000_000 else timestamp)
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    if not now_ms - PRE_LAUNCH_FRESHNESS_MS <= event_ms <= now_ms + 2_000:
        return None
    if creator and not re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{32,44}", creator):
        creator = ""
    return {
        "mint": mint, "signature": signature, "eventType": "create", "txType": "create",
        "eventAt": event_ms, "creator": creator or None, "bondingCurve": pool,
        "launchProtocol": protocol, "launchpad": str(payload.get("launchpad") or protocol)[:32],
        "quoteMint": quote_mint, "pool": pool,
        "name": str(payload.get("name") or "")[:96],
        "symbol": str(payload.get("symbol") or "TOKEN")[:24],
        "uri": str(payload.get("uri") or "")[:512] or None,
        "decimals": payload.get("decimals") if type(payload.get("decimals")) is int else None,
    }


def _shrine_create_transaction_matches_launchpad(
    transaction, *, mint: str, pool: str, protocol: str, slot: int,
) -> bool:
    """Accept only the confirmed transaction that binds mint, pool and launchpad program."""
    if not isinstance(transaction, dict) or transaction.get("slot") != slot:
        return False
    meta = transaction.get("meta")
    if not isinstance(meta, dict) or meta.get("err") is not None:
        return False
    expected_program = SHRINE_LAUNCHPAD_CREATE_PROGRAMS.get(str(protocol or "").upper())
    if not expected_program or not mint or not pool:
        return False
    message = (transaction.get("transaction") or {}).get("message") or {}
    account_keys = message.get("accountKeys") or []
    normalized = [
        item if isinstance(item, str) else item.get("pubkey")
        for item in account_keys if isinstance(item, (str, dict))
    ]
    loaded = meta.get("loadedAddresses") or {}
    if isinstance(loaded, dict):
        normalized.extend(
            item for group in ("writable", "readonly")
            for item in (loaded.get(group) or []) if isinstance(item, str)
        )
    return mint in normalized and pool in normalized and expected_program in normalized


def _enqueue_pre_launch_free_feed(queue, launch, source, state):
    """Nonblocking CREATE-only capture; retain original receive time."""
    mint = str((launch or {}).get("mint") or "").strip()
    signature = str((launch or {}).get("signature") or "").strip()
    kind = str((launch or {}).get("eventType") or (launch or {}).get("txType") or "").lower()
    if kind not in {"create", "new_token"} or source not in {"pumpdev", "pumpportal", "shrine"}:
        state["preLaunchFreeFeedNonCreate"] = int(state.get("preLaunchFreeFeedNonCreate", 0)) + 1
        return False
    if not re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{32,44}", mint) or not re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{80,100}", signature):
        state["preLaunchFreeFeedMissingIdentity"] = int(state.get("preLaunchFreeFeedMissingIdentity", 0)) + 1
        return False
    now_ms = int(time.time() * 1000)
    try:
        event_ms = int(launch.get("eventAt") or now_ms)
    except (TypeError, ValueError, OverflowError):
        return False
    if not now_ms - PRE_LAUNCH_FRESHNESS_MS <= event_ms <= now_ms + 2_000:
        state["preLaunchFreeFeedStaleDrops"] = int(state.get("preLaunchFreeFeedStaleDrops", 0)) + 1
        return False
    key = (mint, signature)
    seen = state.setdefault("_preLaunchFreeSeen", {})
    # Insertion-ordered dict; expire oldest keys and bound memory.
    while seen and (len(seen) >= PRE_LAUNCH_DEDUP_MAX or next(iter(seen.values())) < now_ms-PRE_LAUNCH_FRESHNESS_MS):
        seen.pop(next(iter(seen)))
    if key in seen:
        state["preLaunchFreeFeedDuplicateDrops"] = int(state.get("preLaunchFreeFeedDuplicateDrops", 0)) + 1
        return False
    try:
        queue.put_nowait(({**launch, "_preLaunchReceivedAtMs": min(now_ms,event_ms)}, str(source)))
    except asyncio.QueueFull:
        state["preLaunchFreeFeedQueueDrops"] = int(state.get("preLaunchFreeFeedQueueDrops", 0)) + 1
        state["preLaunchFreeFeedQueueDepth"] = queue.qsize()
        return False
    seen[key] = now_ms
    state["preLaunchFreeFeedQueued"] = int(state.get("preLaunchFreeFeedQueued", 0)) + 1
    state["preLaunchFreeFeedQueueDepth"] = queue.qsize()
    return True

async def _run_pre_launch_free_feed_worker(queue, handler, state, settings_loader, admission=None):
    while True:
        item = await queue.get()
        try:
            settings = await settings_loader()
            branch = settings.get("pre_launch_entry") if isinstance(settings, dict) else None
            if not isinstance(branch, dict) or branch.get("enabled") is not True:
                state["preLaunchFreeFeedDisabledDrops"] = int(state.get("preLaunchFreeFeedDisabledDrops", 0)) + 1
                continue
            launch, source = item
            if int(time.time()*1000) - launch["_preLaunchReceivedAtMs"] >= PRE_LAUNCH_FRESHNESS_MS:
                state["preLaunchFreeFeedStaleDrops"] = int(state.get("preLaunchFreeFeedStaleDrops", 0)) + 1
                continue
            if callable(admission) and not await admission():
                state["preLaunchFreeFeedCapacityDrops"] = int(state.get("preLaunchFreeFeedCapacityDrops", 0)) + 1
                continue
            result = await asyncio.wait_for(handler(launch, source), timeout=PRE_LAUNCH_FREE_HANDLER_TIMEOUT_SECONDS)
            if result is not False:
                state["preLaunchFreeFeedHandled"] = int(state.get("preLaunchFreeFeedHandled", 0)) + 1
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            state["preLaunchFreeFeedWorkerErrors"] = int(state.get("preLaunchFreeFeedWorkerErrors", 0)) + 1
            state["preLaunchFreeFeedLastError"] = type(exc).__name__
            detail = str(exc).replace("\n", " ")[:160]
            log.warning("[Sniper][PreLaunch] isolated CREATE worker failed (%s): %s", type(exc).__name__, detail or "no detail")
        finally:
            queue.task_done()
            state["preLaunchFreeFeedQueueDepth"] = queue.qsize()


log = logging.getLogger("zombcash.sniper.launches")
MINT_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")


def _mark_first_launch_persisted(state: dict, mint: str, signature: str, kind: str) -> bool:
    """Wake Live Entry only after first-launch capture and raw trade rows are durable."""
    if kind not in {"capture", "trade"} or not mint or not signature:
        return False
    pending = state.setdefault("_firstLaunchPersisted", {})
    key = (str(mint), str(signature))
    flags = pending.setdefault(key, set())
    flags.add(kind)
    while len(pending) > 4096:
        pending.pop(next(iter(pending)), None)
    if flags != {"capture", "trade"}:
        return False
    pending.pop(key, None)
    wake = state.get("_liveEntryWakeEvent")
    if isinstance(wake, asyncio.Event):
        wake.set()
        state["firstLaunchEntryWakeSignals"] = int(state.get("firstLaunchEntryWakeSignals", 0)) + 1
        state["firstLaunchEntryWakeLastAt"] = int(time.time() * 1000)
    return True


async def _drain_pumpportal_session_tasks(tasks) -> None:
    """Cancel pending subscriptions and retrieve completed task exceptions."""
    tasks = tuple(task for task in tasks if task is not None)
    for task in tasks:
        if not task.done():
            task.cancel()
    if not tasks:
        return
    for result in await asyncio.gather(*tasks, return_exceptions=True):
        if isinstance(result, asyncio.CancelledError):
            continue
        if isinstance(result, ConnectionError):
            log.debug("[Sniper] PumpPortal subscription ended with closed transport (%s)", type(result).__name__)
        elif isinstance(result, BaseException):
            log.warning("[Sniper] PumpPortal subscription task stopped (%s)", type(result).__name__)

def _pumpportal_reconnect_delay(previous: int, connected_seconds: float, status=None) -> tuple[int, int]:
    """Fast recovery for transport loss; honor slower pacing on auth/rate-limit failures."""
    if status in {401, 403, 429}:
        delay = max(120, min(int(previous), 600))
        return delay, min(600, delay * 2)
    delay = 5 if connected_seconds >= 30 else max(5, min(int(previous), 60))
    return delay, min(60, delay * 2)


async def _cancel_and_await_tasks(tasks) -> None:
    """Cancel application workers and wait for their shutdown to complete."""
    for running_task in tasks:
        if running_task:
            running_task.cancel()
            try:
                await running_task
            except asyncio.CancelledError:
                pass


async def _run_trade_history_pruner(supabase_request, *, sleep=asyncio.sleep) -> None:
    """Keep retention outside ingestion; catch up only with the new bounded RPC."""
    failures = 0
    last_report = -float("inf")
    while True:
        # Retention is not urgent during a DB outage. Do not compete with the
        # circuit breaker or reserve its recovery probe for housekeeping.
        if not getattr(supabase_request, "db_available", lambda: True)():
            await sleep(120)
            continue
        try:
            result = await supabase_request(
                "POST", "rpc/sniper_trade_prune", payload={"p_batch_size": 2000}
            )
            if not isinstance(result, dict) or result.get("ok") is not True:
                raise RuntimeError("trade retention RPC unavailable")
            deleted = int(result.get("deleted") or 0)
            if deleted < 0 or deleted > 2000:
                raise ValueError("unexpected trade prune count")
            failures = 0
            if result.get("retention_hours") != 3:
                # Do not hammer a legacy 48-hour RPC while migration is pending.
                delay = 300
                if time.monotonic() - last_report >= 900:
                    log.warning("[Sniper] Trade retention RPC migration pending")
                    last_report = time.monotonic()
            else:
                # A full batch means more stale rows may remain. Back off when caught up.
                delay = 20 if deleted == 2000 else 60
                if time.monotonic() - last_report >= 900:
                    size = int(result.get("table_bytes") or 0)
                    if size > 300 * 1024 * 1024:
                        log.warning("[Sniper] Trade history retention: bytes=%s deleted=%s batch_size=2000", size, deleted)
                        last_report = time.monotonic()
                    elif deleted == 2000:
                        log.info("[Sniper] Trade history catching up in bounded batches")
                        last_report = time.monotonic()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            failures = min(failures + 1, 3)
            delay = min(300, 120 * (2 ** (failures - 1)))
            if time.monotonic() - last_report >= 900:
                log.warning("[Sniper] Trade history pruning deferred (%s)", type(exc).__name__)
                last_report = time.monotonic()
        await sleep(delay)


def _source_enabled(name: str, default: bool = True) -> bool:
    raw = os.getenv(name, str(default)).strip().lower()
    return raw not in {"0", "false", "no", "off", "disabled"}


FEED_STATE = {
    "connected": False,
    "connectedAt": None,
    "lastEventAt": None,
    "lastTradeAt": None,
    "lastError": None,
    "received": 0,
    "tradesReceived": 0,
    "tradeStreamingEnabled": False,
    "pumpPortalTradeEnabled": False,
    "tradeStreamSource": None,
    "subscribedMints": 0,
    "heliusEnabled": False,
    "heliusConnected": False,
    "heliusConnectedAt": None,
    "quicknodeTradeConnected": False,
    "tradeFeedProvider": None,
    "heliusBudgetBlockedUntil": 0,
    "heliusError": None,
    "heliusLastSignature": None,
    "heliusMissingKeyLogged": False,
    "heliusLookupBudgetSkips": 0,
    "paperEngineEnabled": False,
    "paperEngineStatus": "waiting_for_trade_data_source",
    "paperPriceFeedStatus": "starting",
    "paperPriceFeedMints": 0,
    "paperPriceFeedUpdated": 0,
    "paperPriceFeedNoPair": 0,
    "paperPriceFeedErrors": 0,
    "paperPriceFeedLastAt": None,
    "paperPriceFeedError": None,
    "livePriceFeedStatus": "starting",
    "livePriceFeedMints": 0,
    "livePriceFeedTotalMints": 0,
    "livePriceFeedUpdated": 0,
    "livePriceFeedNoPair": 0,
    "livePriceFeedErrors": 0,
    "livePriceFeedLastAt": None,
    "livePriceFeedError": None,
    "liveFillReconcilerStatus": "starting",
    "liveFillReconcilerLastAt": None,
    "liveFillReconcilerLastSweep": None,
    "liveFillReconcilerLastError": None,
    "liveEntryStatus": "starting",
    "liveEntryLastAt": None,
    "liveEntryLastSweep": None,
    "liveEntryLastError": None,
    "liveExitStatus": "starting",
    "liveExitLastAt": None,
    "liveExitLastSweep": None,
    "liveExitLastError": None,
    "pumpdevEnabled": False,
    "pumpdevConnected": False,
    "pumpdevStatus": "disabled",
    "pumpdevSubscribedMints": 0,
    "pumpdevLastError": None,
    "pumpdevAckCount": 0,
    "pumpdevLastAck": None,
    "pumpdevNoticeCount": 0,
    "pumpdevLastNotice": None,
    "pumpdevTradeEventsSeen": 0,
    "pumpdevTradeEventsRejected": 0,
    "pumpdevTxTypeCounts": {},
    "pumpdevLastMarketEvent": None,
    "pumpdevTradeRejectReasons": {},
    "pumpdevTradePersistErrors": 0,
    "dexScreenerEnabled": False,
    "dexScreenerConnected": False,
    "dexScreenerStatus": "disabled",
    "dexScreenerLastScanAt": None,
    "dexScreenerLastError": None,
    "dexScreenerPairsScanned": 0,
    "dexScreenerCandidatesQueued": 0,
    "pumpPortalTradeEnabled": False,
    "pumpPortalTradeConnected": False,
    "pumpportalTradeStatus": "disabled",
    "pumpportalTradeSubscriptions": 0,
    "pumpportalTradeEventsSeen": 0,
    "pumpportalTradePersistErrors": 0,
    "pumpportalTradeLastError": None,
    "cortoEnabled": False,
    "cortoConnected": False,
    "cortoStatus": "disabled",
    "cortoLastError": None,
    "cortoTradesSeen": 0,
    "cortoTradesPersisted": 0,
    "cortoTradesIgnored": 0,
    "cortoCreatesSeen": 0,
    "cortoMalformedMessages": 0,
    "cortoPersistErrors": 0,
    "cortoLastTradeAt": None,
    "cortoLastTradeMint": None,
    "cortoLastProviderDelayMs": None,
    "cortoAvgProviderDelayMs": None,
    "cortoBuysSeen": 0,
    "cortoSellsSeen": 0,
    "publicnodeEnabled": False,
    "publicnodeConnected": False,
    "publicnodeStatus": "waiting_for_token",
    "publicnodeLastError": None,
    "publicnodeEventsSeen": 0,
    "publicnodeBuysSeen": 0,
    "publicnodeSellsSeen": 0,
    "publicnodeCreatesSeen": 0,
    "publicnodeMigrationsSeen": 0,
    "publicnodeLastLatencyMs": None,
    "publicnodeAvgLatencyMs": None,
    "publicnodeLatencySamples": 0,
    "publicnodeLastSlot": None,
    "publicnodeLastEventType": None,
    "publicnodeLastEventAt": None,
    "cortoLastPersistAt": None,
    "cortoAvailablePools": [],
    "cortoAvailableEvents": [],
    "shrineTradeEnabled": True,
    "shrineTradeConnected": False,
    "shrineTradeStatus": "waiting",
    "shrineTradeSubscriptions": 0,
    "shrineTradeEventsSeen": 0,
    "shrineTradePersistErrors": 0,
    "shrineTradeLastError": None,
    "shrineTradeQueued": 0,
    "shrineTradeQueueDrops": 0,
    "shrineTradeQueueExpired": 0,
    "shrineTradeQueueDeferred": 0,
    "shrineTradeSubscriptionsSent": 0,
    "shrineTradeLastSubscriptionAt": None,
    "shrineTradeLastSubscriptionMint": None,
    "shrineTradeLastEventAt": None,
    "shrineTradeLastEventMint": None,
    "shrineTradeInvalidEvents": 0,
    "shrineTradeLastInvalidReason": None,
    "shrineTradeLastInvalidContext": None,
    "shrinePaperMintTotal": 0,
    "shrinePaperMintsQueued": 0,
    "shrinePaperMintOffset": 0,
    "shrinePaperMintQueueDrops": 0,
    "shrinePaperMintLastError": None,
    "discoveryStatus": "starting",
    "discoveryLastAt": None,
    "discoveryLastError": None,
    "discoverySources": {},
    "discoveryMintsSeen": 0,
    "discoveryCandidatesStored": 0,
    "discoverySubscriptionsQueued": 0,
    "discoveryMetricsUpdated": 0,
}


async def _read_launch_monitoring_opt_in(supabase_request, *, quiet=False):
    """Read aggregate Auto Sniper opt-in without exposing individual users."""
    try:
        enabled = await supabase_request(
            "POST", "rpc/sniper_any_launch_monitoring_enabled", payload={}
        )
    except Exception as exc:
        (log.debug if quiet else log.warning)(
            "[Sniper] Could not read persisted monitoring preference (%s)",
            type(exc).__name__,
        )
        return None
    # An unavailable or malformed RPC result is not an explicit opt-out.
    return enabled if isinstance(enabled, bool) else None


async def _restore_launch_monitoring_opt_in(
    supabase_request, launch_enabled: asyncio.Event, *, sleep=asyncio.sleep,
) -> bool:
    """Restore persisted Auto Sniper opt-in; retry transient reads but fail closed."""
    enabled = None
    for attempt in range(3):
        enabled = await _read_launch_monitoring_opt_in(supabase_request)
        if enabled is not None:
            break
        if attempt < 2:
            await sleep(0.35 * (attempt + 1))
    if enabled is True:
        launch_enabled.set()
        FEED_STATE["paperEngineEnabled"] = True
        return True
    return False



async def _run_launch_monitoring_sync(sync, launch_enabled: asyncio.Event, *, sleep=asyncio.sleep) -> None:
    """Recover the feed after startup/outage without ever overriding persisted opt-in."""
    while True:
        await sleep(120 if launch_enabled.is_set() else 20)
        try:
            await sync(True, reconcile=True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.debug("[Sniper] Monitoring preference reconciliation deferred (%s)", type(exc).__name__)


# PumpDev account dashboard confirmed the free-key monthly trade quota is exhausted.
# Anonymous access allows 5 live subscriptions, but its per-IP monthly trade-message
# quota is 1k (10k only for IPs grandfathered before 2026-10-27); the provider enforces it.
# Resume the configured free key automatically after the account's displayed reset date.
PUMPDEV_ANONYMOUS_FALLBACK_UNTIL_UTC = 1797724800  # 2026-12-20 00:00 UTC
PUMPDEV_ANONYMOUS_SUBSCRIPTION_LIMIT = 5
PUMPDEV_SUBSCRIPTION_IDLE_ROTATE_MS = 10_000
PUMPDEV_SUBSCRIPTION_MAX_AGE_MS = 60_000
PUMPDEV_PENDING_MINT_MAX_AGE_MS = 60_000
PUMPDEV_PENDING_MINT_LIMIT = 25
PUMPDEV_TRADE_SILENCE_SECONDS = 60.0
PUMPDEV_TRADE_SILENCE_MIN_ACKED = 5
PUMPDEV_SILENT_PROBE_LIMIT = 2
PUMPDEV_SILENT_PROBE_ROTATE_MS = 30_000
PUMPDEV_SILENT_PROBE_PERIOD_SECONDS = 180.0
PUMPDEV_SILENT_PROBE_WINDOW_SECONDS = 30.0
# Verified on the account dashboard 2026-12-22: 50k/50k used, January 19 reset.
# Do not switch keys to bypass the provider quota. A real trade may restore the
# original capacity sooner (e.g. a user-authorized quota addition).
PUMPDEV_CONFIRMED_QUOTA_RESET_UTC = 1800316800  # 2027-01-19 00:00 UTC


class PumpDevTradeHealth:
    """Separate control-plane ACKs from actual market trades; keep launch discovery alive."""
    def __init__(self, known_quota_exhausted=False):
        self.sample_started = None
        self.acknowledged = 0
        self.degraded = bool(known_quota_exhausted)
        self.probe_after = 0.0
        self.probe_until = 0.0

    def acknowledge(self, now, count):
        if count <= 0:
            return
        if self.sample_started is None:
            self.sample_started = now
        self.acknowledged += count

    def evaluate(self, now):
        if (self.sample_started is not None and self.acknowledged >= PUMPDEV_TRADE_SILENCE_MIN_ACKED
                and now - self.sample_started >= PUMPDEV_TRADE_SILENCE_SECONDS):
            self.degraded = True
        return self.degraded

    def subscription_capacity(self, now, normal_limit):
        if not self.degraded:
            return normal_limit
        if now >= self.probe_after:
            self.probe_until = now + PUMPDEV_SILENT_PROBE_WINDOW_SECONDS
            self.probe_after = now + PUMPDEV_SILENT_PROBE_PERIOD_SECONDS
        return min(normal_limit, PUMPDEV_SILENT_PROBE_LIMIT) if now < self.probe_until else 0

    def trade(self):
        recovered = self.degraded
        self.sample_started = None
        self.acknowledged = 0
        self.degraded = False
        self.probe_after = self.probe_until = 0.0
        return recovered


def _pumpdev_pending_add(pending, mint: str, queued_at_ms: int, now_ms: int) -> int:
    """Keep a bounded, de-duplicated queue of the freshest launch mints."""
    pending[:] = [
        (queued_mint, queued_at)
        for queued_mint, queued_at in pending
        if now_ms - queued_at < PUMPDEV_PENDING_MINT_MAX_AGE_MS and queued_mint != mint
    ]
    pending.append((mint, queued_at_ms))
    if len(pending) > PUMPDEV_PENDING_MINT_LIMIT:
        del pending[:-PUMPDEV_PENDING_MINT_LIMIT]
    return len(pending)


def _pumpdev_pending_take(pending, now_ms: int):
    """Take the newest still-fresh launch first; discard expired backlog entries."""
    while pending:
        mint, queued_at = pending.pop()
        if now_ms - queued_at < PUMPDEV_PENDING_MINT_MAX_AGE_MS:
            return mint, queued_at
    return None




def _pumpdev_subscription_should_rotate(started_at_ms: int, last_trade_at_ms: int, now_ms: int) -> bool:
    """Rotate quiet subscriptions quickly; retain active tokens up to the first-minute limit."""
    return (
        now_ms - started_at_ms >= PUMPDEV_SUBSCRIPTION_MAX_AGE_MS
        or now_ms - last_trade_at_ms >= PUMPDEV_SUBSCRIPTION_IDLE_ROTATE_MS
    )


def _pumpdev_effective_api_key(configured_key: str, now=None) -> str:
    key = str(configured_key or "").strip()
    if not key:
        return ""
    current_time = time.time() if now is None else float(now)
    if current_time < PUMPDEV_ANONYMOUS_FALLBACK_UNTIL_UTC:
        return ""
    return key


def _pumpdev_safe_subscription_limit(api_key_present: bool, status=None, tier=None) -> int:
    """Stay below the effective PumpDev tier even when a configured key is rejected."""
    if not api_key_present:
        return PUMPDEV_ANONYMOUS_SUBSCRIPTION_LIMIT
    effective_tier = str(tier or "").strip().lower()
    if effective_tier in {"free", "starter", "pro", "whale", "custom"}:
        return 20
    if str(status or "").strip().lower() == "ok" and not effective_tier:
        # PumpDev confirms that the supplied key was applied; remain 5 below its free cap.
        return 20
    return PUMPDEV_ANONYMOUS_SUBSCRIPTION_LIMIT


def _safe_number(value):
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _event_time_ms(payload):
    """Return a trustworthy event timestamp; stale provider clocks must not kill launch windows."""
    raw = payload.get("timestamp") or payload.get("blockTime") or payload.get("createdAt")
    value = _safe_number(raw)
    received_ms = int(time.time() * 1000)
    if value is None or value <= 0:
        return received_ms
    if value < 1000000000000:
        value *= 1000
    event_ms = int(value)
    # PumpPortal payloads can omit timestamps or carry seconds from a delayed
    # cache. Keep real near-live chain timestamps, but anchor clearly stale or
    # future-dated events to observation time so the first-minute window stays usable.
    if abs(event_ms - received_ms) > 120_000:
        return received_ms
    return event_ms


DEXSCREENER_PROFILES_URL = "https://api.dexscreener.com/token-profiles/latest/v1"
DEXSCREENER_BOOSTS_LATEST_URL = "https://api.dexscreener.com/token-boosts/latest/v1"
DEXSCREENER_BOOSTS_TOP_URL = "https://api.dexscreener.com/token-boosts/top/v1"
DEXSCREENER_TOKEN_BATCH_URL = "https://api.dexscreener.com/tokens/v1/solana/{}"
DEXSCREENER_SOL_MINT = "So11111111111111111111111111111111111111112"


def _dexscreener_discovery_mints(payload):
    if not isinstance(payload, list):
        return []
    result = []
    for item in payload:
        if not isinstance(item, dict) or str(item.get("chainId") or "").lower() != "solana":
            continue
        mint = str(item.get("tokenAddress") or "").strip()
        if MINT_RE.fullmatch(mint) and mint not in result:
            result.append(mint)
    return result[:90]


def _dexscreener_pair_activity(pair, diagnostics=None, *, max_move_pct=20.0):
    def reject(reason):
        if isinstance(diagnostics, dict):
            diagnostics[reason] = diagnostics.get(reason, 0) + 1
        return None

    if not isinstance(pair, dict) or str(pair.get("chainId") or "").lower() != "solana":
        return reject("not_solana")
    base = pair.get("baseToken") if isinstance(pair.get("baseToken"), dict) else {}
    quote = pair.get("quoteToken") if isinstance(pair.get("quoteToken"), dict) else {}
    mint = str(base.get("address") or "").strip()
    if not MINT_RE.fullmatch(mint) or mint == DEXSCREENER_SOL_MINT:
        return reject("invalid_mint")
    quote_address = str(quote.get("address") or "")
    quote_symbol = str(quote.get("symbol") or "").upper()
    if quote_address != DEXSCREENER_SOL_MINT and quote_symbol not in {"SOL", "USDC", "USDT"}:
        return reject("unsupported_quote")
    liquidity = _safe_number((pair.get("liquidity") or {}).get("usd")) or 0.0
    volume = pair.get("volume") if isinstance(pair.get("volume"), dict) else {}
    txns = pair.get("txns") if isinstance(pair.get("txns"), dict) else {}
    m5 = txns.get("m5") if isinstance(txns.get("m5"), dict) else {}
    volume_h1 = _safe_number(volume.get("h1")) or 0.0
    buys_m5 = int(_safe_number(m5.get("buys")) or 0)
    sells_m5 = int(_safe_number(m5.get("sells")) or 0)
    price_change = pair.get("priceChange") if isinstance(pair.get("priceChange"), dict) else {}
    change_m5 = _safe_number(price_change.get("m5")) or 0.0
    # DexScreener's marketCap is the market-cap estimate; do not relabel FDV as market cap.
    market_cap_usd = _safe_number(pair.get("marketCap"))
    if market_cap_usd is not None and market_cap_usd <= 0:
        market_cap_usd = None
    # Early impulse intake: keep a modest liquidity floor and positive net
    # demand, while leaving independent-wallet and on-chain flow confirmation
    # to the LIVE candidate SQL rather than requiring a mature market move here.
    if liquidity < 1500:
        return reject("liquidity_below_1_5k")
    if volume_h1 < 750:
        return reject("volume_h1_below_750")
    if buys_m5 < 1:
        return reject("fewer_than_1_buy_m5")
    if buys_m5 < max(1, sells_m5) * 1.25:
        return reject("buy_sell_ratio_below_1_25")
    if change_m5 < 0.1:
        return reject("m5_change_below_0_1pct")
    if change_m5 > max_move_pct:
        return reject(f"m5_change_above_{int(max_move_pct)}pct")
    return {
        "mint": mint,
        "name": str(base.get("name") or "")[:96],
        "symbol": str(base.get("symbol") or "TOKEN")[:24],
        "pair": str(pair.get("pairAddress") or "")[:64],
        "dexId": str(pair.get("dexId") or "").lower(),
        "quoteMint": quote_address,
        "liquidityUsd": liquidity,
        "marketCapUsd": market_cap_usd,
        "volumeH1Usd": volume_h1,
        "buysM5": buys_m5,
        "sellsM5": sells_m5,
        "changeM5Pct": change_m5,
    }


def _normalize_launch_event(payload, source="pumpportal"):
    if not isinstance(payload, dict):
        return None
    event_type = str(payload.get("txType") or payload.get("type") or "").strip().lower()
    if event_type not in {"create", "create_pool", "new_token", "complete", "migration", "migrate"}:
        return None
    mint = str(payload.get("mint") or "").strip()
    if not MINT_RE.fullmatch(mint):
        return None
    # Keep token quantity (initialBuy) separate from the creator's SOL spend.
    # Only explicit SOL-denominated fields are accepted; never infer SOL from token units.
    creator_buy_sol = None
    explicit_sol_keys = (
        "creatorBuySol", "creatorBuySOL", "creator_buy_sol",
        "initialBuySol", "initialBuySOL", "initial_buy_sol",
        "devBuySol", "devBuySOL", "dev_buy_sol",
    )
    for key in explicit_sol_keys:
        if key in payload and payload.get(key) not in (None, ""):
            creator_buy_sol = _safe_number(payload.get(key))
            break
    # PumpDev's generic solAmount is SOL-denominated only for native-SOL quotes.
    # Do not mistake a non-SOL quote amount for SOL spend.
    if creator_buy_sol is None and payload.get("quoteMint") == PUMPDEV_SOL_MINT:
        creator_buy_sol = _safe_number(payload.get("solAmount"))
    if creator_buy_sol is not None and creator_buy_sol <= 0:
        creator_buy_sol = None

    return {
        "mint": mint,
        "source": str(source or "pumpportal")[:32],
        "signature": str(payload.get("signature") or "")[:128] or None,
        "name": str(payload.get("name") or "")[:96],
        "symbol": str(payload.get("symbol") or "TOKEN")[:24],
        "creator": str(payload.get("traderPublicKey") or payload.get("creator") or "")[:64] or None,
        "bondingCurve": str(payload.get("bondingCurve") or payload.get("bonding_curve") or "")[:64] or None,
        "uri": str(payload.get("uri") or "")[:512] or None,
        "pool": str(payload.get("pool") or payload.get("poolKey") or "")[:64] or None,
        "isMayhem": any(payload.get(k) is True for k in ("isMayhem", "is_mayhem", "mayhem", "mayhemMode", "mayhem_mode")),
        "initialBuy": _safe_number(payload.get("initialBuy")),
        "creatorBuySol": creator_buy_sol,
        "marketCapSol": _safe_number(payload.get("marketCapSol")),
        "vSolInBondingCurve": _safe_number(payload.get("vSolInBondingCurve")),
        "vTokensInBondingCurve": _safe_number(payload.get("vTokensInBondingCurve")),
        "eventType": event_type,
        "txType": event_type,
        # Keep launch age aligned with the receive clock if provider time is stale.
        "eventAt": (
            int(time.time() * 1000)
            if abs(_event_time_ms(payload) - int(time.time() * 1000)) > 120_000
            else _event_time_ms(payload)
        ),
    }



PUMPDEV_SOL_MINT = "So11111111111111111111111111111111111111112"

def _normalize_pumpdev_trade_event(payload):
    if not isinstance(payload, dict) or str(payload.get("txType") or "").lower() not in {"buy", "sell"}:
        return None
    mint = str(payload.get("mint") or "").strip()
    signature = str(payload.get("signature") or "").strip()
    if not MINT_RE.fullmatch(mint) or not signature or payload.get("quoteMint") != PUMPDEV_SOL_MINT:
        return None
    # quoteMint is explicit in the trade event. When it is the canonical WSOL
    # mint, no external quote-context lookup is needed to interpret SOL amounts.
    sol_amount = _safe_number(payload.get("solAmount"))
    if sol_amount is None:
        sol_amount = _safe_number(payload.get("quoteAmount"))
    token_amount_raw = _safe_number(payload.get("tokenAmount"))
    # PumpDev tokenAmount and bonding-curve virtual token reserves are raw SPL units (6 decimals).
    token_amount = token_amount_raw / 1_000_000 if token_amount_raw is not None else None
    v_sol = _safe_number(payload.get("vSolInBondingCurve"))
    v_tokens_raw = _safe_number(payload.get("vTokensInBondingCurve"))
    v_tokens = v_tokens_raw / 1_000_000 if v_tokens_raw is not None else None
    if str(payload.get("source") or "").lower() == "pumpswap":
        effective = _safe_number(payload.get("poolEffectiveQuoteReservesUi"))
        if effective is None:
            raw = _safe_number(payload.get("poolEffectiveQuoteReserves"))
            effective = raw / 1_000_000_000 if raw is not None else None
        base = _safe_number(payload.get("poolBaseReservesUi"))
        if base is None:
            raw = _safe_number(payload.get("poolBaseReserves"))
            base = raw / 1_000_000 if raw is not None else None
        v_sol, v_tokens = effective, base
    if any(v is None or v <= 0 for v in (sol_amount, token_amount, v_sol, v_tokens)):
        return None
    price = sol_amount / token_amount
    if not math.isfinite(price) or price <= 0:
        return None
    stamp = _safe_number(payload.get("timestamp"))
    event_at = int(time.time() * 1000) if stamp is None or stamp <= 0 else int(stamp * 1000 if stamp < 1_000_000_000_000 else stamp)
    return {"mint": mint, "signature": signature[:128], "side": str(payload["txType"]).lower(),
            "solAmount": sol_amount, "tokenAmount": token_amount, "priceSol": price,
            "marketCapSol": _safe_number(payload.get("marketCapSol")),
            "vSolInBondingCurve": v_sol, "vTokensInBondingCurve": v_tokens,
            "eventAt": event_at, "trader": str(payload.get("traderPublicKey") or "")[:64] or None,
            "source": "pumpdev"}


def _normalize_pumpportal_trade_event(payload):
    """Normalize PumpPortal trade payloads to the shared on-chain trade schema."""
    if not isinstance(payload, dict) or str(payload.get("txType") or "").lower() not in {"buy", "sell"}:
        return None
    mint = str(payload.get("mint") or "").strip()
    signature = str(payload.get("signature") or "").strip()
    if not MINT_RE.fullmatch(mint) or not signature:
        return None
    if payload.get("quoteMint") and payload.get("quoteMint") != PUMPDEV_SOL_MINT:
        return None
    sol_amount = _safe_number(payload.get("solAmount"))
    token_raw = _safe_number(payload.get("tokenAmount"))
    # PumpPortal payloads expose tokenAmount and curve reserves in UI units.
    token_amount = token_raw
    v_sol = _safe_number(payload.get("vSolInBondingCurve"))
    v_tokens = _safe_number(payload.get("vTokensInBondingCurve"))
    if str(payload.get("pool") or payload.get("source") or "").lower() in {"pumpswap", "pump-amm"}:
        quote = _safe_number(payload.get("poolEffectiveQuoteReservesUi"))
        if quote is None:
            quote = _safe_number(payload.get("poolEffectiveQuoteReserves"))
            quote = quote / 1_000_000_000 if quote is not None else None
        base = _safe_number(payload.get("poolBaseReservesUi"))
        if base is None:
            base = _safe_number(payload.get("poolBaseReserves"))
            base = base / 1_000_000 if base is not None else None
        v_sol, v_tokens = quote, base
    if sol_amount is None or sol_amount <= 0 or token_amount is None or token_amount <= 0:
        return None
    if v_sol is None or v_sol <= 0 or v_tokens is None or v_tokens <= 0:
        # Derive price from trade amounts when reserve fields are absent.
        price = sol_amount / token_amount
        v_sol, v_tokens = price, 1.0
    else:
        price = v_sol / v_tokens
    if not math.isfinite(price) or price <= 0:
        return None
    stamp = _safe_number(payload.get("timestamp"))
    event_at = int(time.time() * 1000) if stamp is None or stamp <= 0 else int(stamp * 1000 if stamp < 1_000_000_000_000 else stamp)
    return {
        "mint": mint, "signature": signature[:128], "side": str(payload["txType"]).lower(),
        "solAmount": sol_amount, "tokenAmount": token_amount, "priceSol": price,
        "marketCapSol": _safe_number(payload.get("marketCapSol")),
        "vSolInBondingCurve": v_sol, "vTokensInBondingCurve": v_tokens,
        "eventAt": event_at, "trader": str(payload.get("traderPublicKey") or "")[:64] or None,
        "source": "pumpportal",
    }


def register_sniper_launch_feed(app: web.Application, supabase_request, allowed_origin: str) -> None:
    launch_enabled = asyncio.Event()
    pumpportal_mint_queue = asyncio.Queue(maxsize=1000)
    pre_launch_free_create_queue = asyncio.Queue(maxsize=PRE_LAUNCH_FREE_QUEUE_MAXSIZE)
    shrine_create_signature_queue = asyncio.Queue(maxsize=64)
    FEED_STATE["_preLaunchReadyWakeEvent"] = asyncio.Event()
    FEED_STATE["_preLaunchConfirmWakeEvent"] = asyncio.Event()
    shrine_mint_queues = [asyncio.Queue(maxsize=25) for _ in range(SHRINE_SOCKET_SHARDS)]
    # Dedicated high-priority DEX queue: DEX signals must not be dropped behind
    # a burst of Pump launch notifications.
    shrine_dex_mint_queues = [asyncio.Queue(maxsize=100) for _ in range(SHRINE_SOCKET_SHARDS)]
    shrine_paper_mint_queues = [asyncio.Queue(maxsize=40) for _ in range(SHRINE_SOCKET_SHARDS)]
    shrine_feed_states = [{} for _ in range(SHRINE_SOCKET_SHARDS)]
    shrine_metadata_gate = ShrineMetadataGate()
    active_launch_ws = None
    active_pumpdev_ws = None
    helius_active_mints = {}
    helius_priority_mints = set()
    helius_mints_changed = asyncio.Event()

    monitoring_lock = asyncio.Lock()
    trade_event_queue = asyncio.Queue(maxsize=5000)
    live_mark_event_queue = asyncio.Queue(maxsize=1000)
    launch_event_queue = asyncio.Queue(maxsize=2000)
    first_buy_queue = asyncio.Queue(maxsize=256)
    first_launch_entry_queue = asyncio.Queue(maxsize=256)
    position_mint_queues = [asyncio.Queue(maxsize=40) for _ in shrine_mint_queues]
    capture = SignalCapturePolicy(FEED_STATE, discovery_source_enabled)

    async def first_buy_capture_worker():
        # All first-buy transactions are tiny, isolated from the broad market queue.
        # Enrich only substantial first buys, with bounded batches of aggregator requests.
        timeout = ClientTimeout(total=3, connect=1)
        while True:
            first = await first_buy_queue.get()
            items = [first]
            while len(items) < 16:
                try:
                    items.append(first_buy_queue.get_nowait())
                except asyncio.QueueEmpty:
                    break
            original_items = items
            try:
                if not capture.enabled:
                    continue
                now_ms = int(time.time() * 1000)
                items = [item for item in items if -5_000 <= now_ms - int(item["trade"]["eventAt"]) <= 35_000]
                if not items:
                    continue
                response = await supabase_request(
                    "POST", "rpc/sniper_first_launch_buy_capture_batch", payload={"p_rows": items}
                )
                if not isinstance(response, dict) or response.get("ok") is not True:
                    raise RuntimeError("first_buy_capture_unavailable")
                FEED_STATE["firstBuySignalsCaptured"] = int(FEED_STATE.get("firstBuySignalsCaptured", 0)) + int(response.get("inserted", 0))
                for item in items:
                    event = item.get("trade") if isinstance(item, dict) else None
                    if isinstance(event, dict):
                        _mark_first_launch_persisted(FEED_STATE, event.get("mint"), event.get("signature"), "capture")
                # A weak first purchase is recorded but never replaced by a later big one.
                bucket = {}
                for item in items:
                    event = item["trade"]
                    if float(event["solAmount"]) >= 0.2:
                        bucket[event["mint"]] = {"sources": {"launch_first_buy"},
                                                "details": {"launch_first_buy": {"signature": event["signature"]}}}
                if bucket:
                    async with ClientSession(timeout=timeout) as session:
                        rows = await _enrich_candidates(session, bucket, max_mints=16)
                    if rows:
                        # The lean first-buy RPC does not run the broad discovery
                        # refresh and never writes a second raw market tick.
                        snapshots = [{
                            "mint": row["mint"],
                            "signature": bucket[row["mint"]]["details"]["launch_first_buy"]["signature"],
                            **{key: row.get(key) for key in (
                                "liquidity_usd", "market_cap_usd", "volume_m5_usd", "buys_m5", "sells_m5"
                            )},
                        } for row in rows if row.get("mint") in bucket]
                        if snapshots:
                            stored = await supabase_request("POST", "rpc/sniper_first_launch_buy_snapshot_batch", payload={"p_rows": snapshots})
                            FEED_STATE["firstBuyAggregatorSnapshots"] = int(FEED_STATE.get("firstBuyAggregatorSnapshots", 0)) + int(stored or 0)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                FEED_STATE["firstBuyCaptureErrors"] = int(FEED_STATE.get("firstBuyCaptureErrors", 0)) + 1
                log.warning("[Sniper] First-buy capture or enrichment unavailable (%s)", type(exc).__name__)
            finally:
                for _ in range(len(original_items)):
                    first_buy_queue.task_done()

    def capture_raw_trade(event, source):
        if not getattr(supabase_request, "db_available", lambda: True)():
            return False
        mint = str(event.get("mint") or "")
        if not getattr(supabase_request, "market_storage_available", lambda: True)():
            # Only retain ticks for the last known open-position set. Do not
            # enqueue First Launch or DEX candidates during storage pressure.
            return mint in FEED_STATE.get("_shrineProtectedMints", ())
        if not capture.enabled:
            return True
        first_launch_trade_source = str(source or "").lower() in {"pumpdev", "pumpportal", "shrine"}
        signal = capture.first_buy(event) if first_launch_trade_source else None
        first_window_buy = (
            signal is None
            and first_launch_trade_source
            and str(event.get("side") or "").lower() == "buy"
            and capture.claim_first_window_buy(event)
        )
        if signal is not None or first_window_buy:
            launch = signal.get("launch") if signal is not None else capture.launches.get(mint)
            launch_source = str((launch or {}).get("source") or "")
            if signal is not None:
                FEED_STATE["firstLaunchEntryDetected"] = int(FEED_STATE.get("firstLaunchEntryDetected", 0)) + 1
            else:
                FEED_STATE["firstLaunchWindowBuyEventsQueued"] = int(
                    FEED_STATE.get("firstLaunchWindowBuyEventsQueued", 0)
                ) + 1
            # Re-evaluate the First Launch candidate after each distinct BUY in
            # its original 3-second window. The first BUY alone is not enough to
            # evaluate the 50% largest-purchase concentration rule.
            queued_at_ms = int(time.time() * 1000)
            try:
                first_launch_entry_queue.put_nowait((dict(event), source, queued_at_ms, launch_source))
                FEED_STATE.setdefault("_firstLaunchQueuedMints", set()).add(mint)
                FEED_STATE["firstLaunchEntryQueued"] = int(FEED_STATE.get("firstLaunchEntryQueued", 0)) + 1
            except asyncio.QueueFull:
                FEED_STATE["firstLaunchEntryQueueDrops"] = int(FEED_STATE.get("firstLaunchEntryQueueDrops", 0)) + 1
                log.warning("[Sniper][FirstLaunch] dedicated event queue full mint=%s", mint[:64])
            finally:
                FEED_STATE["firstLaunchEntryQueueDepth"] = first_launch_entry_queue.qsize()
            if signal is not None:
                try:
                    first_buy_queue.put_nowait(signal)
                except asyncio.QueueFull:
                    # Never promote another purchase after queue loss.
                    FEED_STATE["firstBuyQueueDrops"] = int(FEED_STATE.get("firstBuyQueueDrops", 0)) + 1
        pre_launch_wanted = capture.pre_launch_trade_wanted(event, claim=True)
        wanted = capture.raw_wanted(mint) or pre_launch_wanted
        if not wanted:
            FEED_STATE["marketTicksFiltered"] = int(FEED_STATE.get("marketTicksFiltered", 0)) + 1
        return wanted

    async def live_position_subscription_worker():
        # Position prices/SELL protection are independent of entry-source switches.
        # Reuse the successful live mark worker snapshot; do not introduce DB polling.
        while True:
            if capture.enabled:
                for mint in FEED_STATE.get("_shrineProtectedMints", ()):
                    queue = position_mint_queues[shrine_socket_shard_index(mint, len(position_mint_queues))]
                    enqueue_fresh_launch_mint(queue, mint, int(time.time() * 1000), FEED_STATE)
            await asyncio.sleep(5)


    async def _batch_persist_worker(queue: asyncio.Queue, rpc_name: str, kind: str) -> None:
        pending = []
        retry_delay = 1.0
        while True:
            if not pending:
                pending.append(await queue.get())
                deadline = asyncio.get_running_loop().time() + 0.25
                while len(pending) < 16:
                    remaining = deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        break
                    try:
                        pending.append(await asyncio.wait_for(queue.get(), timeout=remaining))
                    except asyncio.TimeoutError:
                        break
            if not getattr(supabase_request, "market_storage_available", lambda: True)():
                protected = FEED_STATE.get("_shrineProtectedMints", ())
                retained = [item for item in pending if item[0].get("mint") in protected]
                for _ in range(len(pending) - len(retained)):
                    queue.task_done()
                pending = retained
                if not pending:
                    continue
            if capture.enabled:
                now_ms = int(time.time() * 1000)
                retained = [item for item in pending
                            if (now_ms - int(item[0].get("eventAt") or 0) <= 60_000)
                            and (kind != "trade" or capture.raw_wanted(item[0].get("mint")) or capture.pre_launch_trade_wanted(item[0]))]
                for _ in range(len(pending) - len(retained)):
                    queue.task_done()
                pending = retained
                if not pending:
                    continue
            events = [item[0] for item in pending]
            sources = {item[1] for item in pending}
            try:
                result = await supabase_request(
                    "POST", f"rpc/{rpc_name}", payload={"p_events": events}
                )
                accepted = int(result.get("accepted") or 0) if isinstance(result, dict) else len(events)
                if accepted != len(events):
                    raise RuntimeError(f"{rpc_name} accepted {accepted}/{len(events)} events")
                for _ in pending:
                    queue.task_done()
                now_ms = int(time.time() * 1000)
                if kind == "trade":
                    wake_exit_for_persisted_sells(FEED_STATE, events)
                    for event, _source in pending:
                        if isinstance(event, dict) and str(event.get("side") or "").lower() == "buy":
                            _mark_first_launch_persisted(FEED_STATE, event.get("mint"), event.get("signature"), "trade")
                            if capture.pre_launch_buy_wanted(event):
                                FEED_STATE["_preLaunchReadyWakeEvent"].set()
                    FEED_STATE["tradesReceived"] = int(FEED_STATE.get("tradesReceived", 0)) + accepted
                    FEED_STATE["lastTradeAt"] = now_ms
                    FEED_STATE["tradeBatchPersistErrors"] = 0
                    if "pumpdev" in sources:
                        FEED_STATE["pumpdevLastError"] = None
                    if "pumpportal" in sources:
                        FEED_STATE["pumpportalTradeLastError"] = None
                    if "helius" in sources:
                        helius_count = sum(1 for item in pending if item[1] == "helius")
                        FEED_STATE["heliusPendingWrites"] = max(0, int(FEED_STATE.get("heliusPendingWrites", 0)) - helius_count)
                        FEED_STATE["heliusTradesPersisted"] = int(FEED_STATE.get("heliusTradesPersisted", 0)) + helius_count
                        FEED_STATE["heliusTradeBatchRequests"] = int(FEED_STATE.get("heliusTradeBatchRequests", 0)) + 1
                        FEED_STATE["heliusTradeBatchEvents"] = int(FEED_STATE.get("heliusTradeBatchEvents", 0)) + helius_count
                        FEED_STATE["heliusError"] = None
                        last_helius = next((item[0] for item in reversed(pending) if item[1] == "helius"), None)
                        if isinstance(last_helius, dict) and last_helius.get("signature"):
                            FEED_STATE["heliusLastSignature"] = str(last_helius["signature"])[:128]
                else:
                    FEED_STATE["received"] = int(FEED_STATE.get("received", 0)) + accepted
                    FEED_STATE["lastEventAt"] = now_ms
                    FEED_STATE["lastError"] = None
                    FEED_STATE["launchBatchPersistErrors"] = 0
                FEED_STATE["tradeBatchQueueSize" if kind == "trade" else "launchBatchQueueSize"] = queue.qsize()
                pending = []
                retry_delay = 1.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if kind == "trade":
                    FEED_STATE["tradeBatchPersistErrors"] = int(FEED_STATE.get("tradeBatchPersistErrors", 0)) + 1
                    if "pumpdev" in sources:
                        FEED_STATE["pumpdevLastError"] = type(exc).__name__
                    if "pumpportal" in sources:
                        FEED_STATE["pumpportalTradeLastError"] = type(exc).__name__
                    if "helius" in sources:
                        FEED_STATE["heliusPersistErrors"] = int(FEED_STATE.get("heliusPersistErrors", 0)) + 1
                        FEED_STATE["heliusError"] = type(exc).__name__
                else:
                    FEED_STATE["launchBatchPersistErrors"] = int(FEED_STATE.get("launchBatchPersistErrors", 0)) + 1
                    FEED_STATE["lastError"] = type(exc).__name__
                log.warning("[Sniper] %s batch persistence failed size=%s (%s); retaining batch",
                            kind.capitalize(), len(pending), type(exc).__name__)
                await asyncio.sleep(retry_delay)
                retry_delay = min(30.0, retry_delay * 2.0)

    async def queue_live_mark_event(event: dict, source: str) -> None:
        mark_event = dict(event) if isinstance(event, dict) else None
        if mark_event is None:
            return
        if capture.enabled and mark_event.get("mint") not in FEED_STATE.get("_shrineProtectedMints", ()):
            return
        mark_event["source"] = {"helius": "helius_standard_ws"}.get(str(source).lower(), str(source).lower())
        try:
            live_mark_event_queue.put_nowait(mark_event)
        except asyncio.QueueFull:
            FEED_STATE["livePriceEventQueueDrops"] = int(FEED_STATE.get("livePriceEventQueueDrops", 0)) + 1

    async def persist_trade(event: dict, source: str) -> None:
        await queue_live_mark_event(event, source)
        if not capture_raw_trade(event, source):
            return
        try:
            trade_event_queue.put_nowait((event, source))
        except asyncio.QueueFull as exc:
            FEED_STATE["tradeBatchQueueDropped"] = int(FEED_STATE.get("tradeBatchQueueDropped", 0)) + 1
            raise RuntimeError("trade_batch_queue_full") from exc
        FEED_STATE["tradesQueued"] = int(FEED_STATE.get("tradesQueued", 0)) + 1
        if source == "helius":
            FEED_STATE["heliusPendingWrites"] = int(FEED_STATE.get("heliusPendingWrites", 0)) + 1
            FEED_STATE["heliusTradesQueued"] = int(FEED_STATE.get("heliusTradesQueued", 0)) + 1
        FEED_STATE["tradeBatchQueueSize"] = trade_event_queue.qsize()


    async def live_trade_mark_worker() -> None:
        while True:
            first = await live_mark_event_queue.get()
            batch = [first]
            deadline = asyncio.get_running_loop().time() + 0.025
            while len(batch) < 64:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0: break
                try: batch.append(await asyncio.wait_for(live_mark_event_queue.get(), timeout=remaining))
                except asyncio.TimeoutError: break
            try:
                if not launch_enabled.is_set(): continue
                protected = set(FEED_STATE.get("_shrineProtectedMints", ()))
                protected_at = float(FEED_STATE.get("_shrineProtectedMintsAt", 0) or 0)
                if time.monotonic() - protected_at > 90.0:
                    FEED_STATE["livePriceEventStaleCacheDrops"] = int(FEED_STATE.get("livePriceEventStaleCacheDrops", 0)) + len(batch)
                    continue
                latest_by_mint = {}
                for event in batch:
                    if not isinstance(event, dict): continue
                    mint = str(event.get("mint") or "")
                    if mint not in protected: continue
                    stamp = int(_safe_number(event.get("eventAt")) or 0)
                    previous = latest_by_mint.get(mint)
                    if previous is None or stamp >= int(_safe_number(previous.get("eventAt")) or 0): latest_by_mint[mint] = event
                for mint, event in latest_by_mint.items():
                    try:
                        mark = normalize_trade_feed_paper_mark(event, mint, int(time.time() * 1000))
                        if mark is None:
                            FEED_STATE["livePriceEventInvalid"] = int(FEED_STATE.get("livePriceEventInvalid", 0)) + 1
                            continue
                        saved = await _save_live_price_mark(supabase_request, mark)
                        if saved:
                            FEED_STATE["livePriceEventMarks"] = int(FEED_STATE.get("livePriceEventMarks", 0)) + saved
                            FEED_STATE["livePriceEventLastLatencyMs"] = max(0, int(time.time() * 1000) - int(mark["observedAt"]))
                            FEED_STATE["livePriceEventLastAt"] = int(time.time() * 1000)
                            wake = FEED_STATE.get("_liveExitWakeEvent")
                            if isinstance(wake, asyncio.Event):
                                wake.set()
                                FEED_STATE["livePriceEventExitWakeSignals"] = int(FEED_STATE.get("livePriceEventExitWakeSignals", 0)) + 1
                    except asyncio.CancelledError: raise
                    except Exception as exc:
                        FEED_STATE["livePriceEventErrors"] = int(FEED_STATE.get("livePriceEventErrors", 0)) + 1
                        log.debug("[Sniper] Event-driven Live price mark deferred (%s)", type(exc).__name__)
            finally:
                for _ in batch: live_mark_event_queue.task_done()

    async def persist_launch(event: dict) -> None:
        if not getattr(supabase_request, "db_available", lambda: True)():
            return
        source = str(event.get("source") or event.get("eventSource") or "unknown")[:32]
        try:
            launch_event_queue.put_nowait((event, source))
        except asyncio.QueueFull as exc:
            FEED_STATE["launchBatchQueueDropped"] = int(FEED_STATE.get("launchBatchQueueDropped", 0)) + 1
            raise RuntimeError("launch_batch_queue_full") from exc
        FEED_STATE["launchesQueued"] = int(FEED_STATE.get("launchesQueued", 0)) + 1
        FEED_STATE["launchBatchQueueSize"] = launch_event_queue.qsize()

    async def set_enabled(enabled: bool, *, reconcile: bool = False) -> None:
        nonlocal active_launch_ws, active_pumpdev_ws
        async with monitoring_lock:
            persisted = await _read_launch_monitoring_opt_in(supabase_request, quiet=reconcile)
            if persisted is None:
                # If the database cannot confirm a new opt-in, do not start new feeds.
                # An explicit opt-out still stops this process immediately.
                if enabled or reconcile:
                    return
                effective_enabled = False
            else:
                # Feeds are shared by all registered users: one user's opt-out must not
                # stop monitoring while another Paper-mode user remains opted in.
                effective_enabled = persisted
            if reconcile and effective_enabled == launch_enabled.is_set():
                return
            if effective_enabled:
                launch_enabled.set()
                FEED_STATE["paperEngineEnabled"] = True
                log.info("[Sniper] Launch monitoring active from persisted enabled Auto Sniper settings")
                return
            launch_enabled.clear()
            helius_active_mints.clear()
            helius_priority_mints.clear()
            helius_mints_changed.set()
            FEED_STATE["paperEngineEnabled"] = False
            for ws in (active_launch_ws, active_pumpdev_ws):
                if ws is not None and not ws.closed:
                    await ws.close()
            FEED_STATE.update({"connected": False, "lastError": None})
            log.info("[Sniper] Launch monitoring stopped; no enabled Auto Sniper users remain opted in")

    pre_launch_admission_lock = asyncio.Lock()

    async def _pre_launch_admission_available():
        settings = FEED_STATE.get("discoverySourceSettings")
        branch = settings.get("pre_launch_entry") if isinstance(settings, dict) else None
        if (not isinstance(branch, dict) or branch.get("enabled") is not True
                or not getattr(supabase_request, "db_available", lambda: True)()
                or not getattr(supabase_request, "market_storage_available", lambda: True)()
                or not live_execution_enabled() or not live_buy_enabled() or not live_execution_ready()):
            FEED_STATE["preLaunchAdmissionAvailable"] = False
            FEED_STATE["_preLaunchAdmissionUntil"] = 0.0
            return False
        async with pre_launch_admission_lock:
            if time.monotonic() < FEED_STATE.get("_preLaunchAdmissionUntil", 0):
                return FEED_STATE.get("preLaunchAdmissionAvailable") is True
            try:
                async with priority_context("buy"):
                    value = await supabase_request("POST", "rpc/sniper_pre_launch_admission", payload={})
                allowed = value is True
            except asyncio.CancelledError:
                raise
            except Exception:
                allowed = False
            FEED_STATE["preLaunchAdmissionAvailable"] = allowed
            FEED_STATE["_preLaunchAdmissionUntil"] = time.monotonic() + PRE_LAUNCH_ADMISSION_TTL
            return allowed

    async def _persist_pre_launch_free_feed_create(launch, source):
        """Persist a free-feed CREATE; called only by isolated queue worker."""
        mint = str((launch or {}).get("mint") or "").strip()
        signature = str((launch or {}).get("signature") or "").strip()
        if not mint or not signature:
            FEED_STATE["preLaunchFreeFeedMissingIdentity"] = int(FEED_STATE.get("preLaunchFreeFeedMissingIdentity", 0)) + 1
            return False
        received_ms = launch["_preLaunchReceivedAtMs"]
        status = None
        status_attempts = 5 if source == "shrine" else 2
        for attempt in range(status_attempts):
            if int(time.time()*1000) - received_ms >= PRE_LAUNCH_FRESHNESS_MS:
                return False
            try:
                status = await fetch_signature_status(signature)
            except Exception:
                status = None
            slot = status.get("slot") if isinstance(status, dict) else None
            if isinstance(slot, int) and not isinstance(slot, bool) and slot > 0:
                break
            if attempt + 1 < status_attempts:
                await asyncio.sleep(min(0.25 * (attempt + 1), 1.0))
        slot = status.get("slot") if isinstance(status, dict) else None
        if not isinstance(slot, int) or isinstance(slot, bool) or slot <= 0 or status.get("err") is not None:
            FEED_STATE["preLaunchFreeFeedAwaitingConfirmation"] = int(FEED_STATE.get("preLaunchFreeFeedAwaitingConfirmation", 0)) + 1
            return False
        if int(time.time()*1000) - received_ms >= PRE_LAUNCH_FRESHNESS_MS:
            return False
        # The confirmation worker may reuse this very recent RPC evidence, but
        # still verifies the confirmed transaction, slot, mint and curve.
        if status.get("confirmationStatus") in {"confirmed", "finalized"}:
            cached = FEED_STATE.setdefault("_preLaunchConfirmedStatuses", {})
            cached[signature] = (time.monotonic(), dict(status))
            while len(cached) > PRE_LAUNCH_DEDUP_MAX:
                cached.pop(next(iter(cached)))
        create = PreLaunchCreate(
            mint=mint, signature=signature, creation_slot=slot,
            bonding_curve=_pre_launch_curve_address(launch),
            creator=str((launch or {}).get("creator") or ""),
        )
        envelope = {
            "create": create,
            "received_at_ms": received_ms,
            "source_attribution": build_source_attribution(create, event_source=source),
        }
        attribution = envelope["source_attribution"]
        if source == "shrine":
            attribution.update({
                "launch_protocol": str(launch.get("launchProtocol") or "")[:32],
                "launchpad": str(launch.get("launchpad") or "")[:32],
                "quote_mint": str(launch.get("quoteMint") or "")[:44],
                "source_platform": "shrine",
            })
        async with priority_context("buy"):
            result = await supabase_request(
                "POST", "rpc/sniper_pre_launch_create_upsert",
                payload={
                    "p_mint": create.mint,
                    "p_creation_signature": create.signature,
                    "p_creation_slot": create.creation_slot,
                    "p_bonding_curve": create.bonding_curve or None,
                    "p_creator": create.creator or None,
                    "p_event_source": str(attribution.get("event_source") or source),
                    "p_received_at_ms": envelope["received_at_ms"],
                    "p_attribution": attribution,
                },
            )
        if isinstance(result, dict) and result.get("reason") == "stale_over_30s":
            FEED_STATE["preLaunchFreeFeedStaleDrops"] = int(FEED_STATE.get("preLaunchFreeFeedStaleDrops", 0)) + 1
            return False
        if not isinstance(result, dict) or result.get("ok") is not True:
            FEED_STATE["preLaunchFreeFeedPersistErrors"] = int(FEED_STATE.get("preLaunchFreeFeedPersistErrors", 0)) + 1
            raise RuntimeError("pre_launch_free_feed_persist_failed")
        FEED_STATE["preLaunchFreeFeedCreatesSeen"] = int(FEED_STATE.get("preLaunchFreeFeedCreatesSeen", 0)) + 1
        FEED_STATE["preLaunchFreeFeedLastSource"] = source
        FEED_STATE["_preLaunchConfirmWakeEvent"].set()
        return True

    def _pre_launch_free_feed_create(launch, source):
        settings = FEED_STATE.get("discoverySourceSettings")
        branch = settings.get("pre_launch_entry") if isinstance(settings, dict) else None
        if not isinstance(branch, dict) or branch.get("enabled") is not True:
            return False
        if (not getattr(supabase_request, "db_available", lambda: True)()
                or not getattr(supabase_request, "market_storage_available", lambda: True)()
                or not live_execution_enabled() or not live_buy_enabled() or not live_execution_ready()):
            return False
        if time.monotonic() < FEED_STATE.get("_preLaunchAdmissionUntil", 0) and FEED_STATE.get("preLaunchAdmissionAvailable") is False:
            FEED_STATE["preLaunchFreeFeedCapacityDrops"] = int(FEED_STATE.get("preLaunchFreeFeedCapacityDrops", 0)) + 1
            return False
        if pre_launch_free_create_queue.full():
            FEED_STATE["preLaunchFreeFeedQueueDrops"] = int(FEED_STATE.get("preLaunchFreeFeedQueueDrops",0))+1
            return False
        if (not isinstance(launch, dict)
                or not re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{80,100}", str(launch.get("signature") or ""))
                or not capture.register_pre_launch(launch)):
            return False
        return _enqueue_pre_launch_free_feed(pre_launch_free_create_queue, launch, source, FEED_STATE)

    def _queue_shrine_create_signature_lookup(launch):
        settings = FEED_STATE.get("discoverySourceSettings")
        branch_settings = settings.get("pre_launch_entry") if isinstance(settings, dict) else None
        if (not isinstance(branch_settings, dict) or branch_settings.get("enabled") is not True
                or not live_execution_enabled() or not live_buy_enabled() or not live_execution_ready()
                or not getattr(supabase_request, "db_available", lambda: True)()
                or not isinstance(launch, dict)
                or not MINT_RE.fullmatch(str(launch.get("mint") or ""))):
            return False
        mint = str(launch.get("mint") or "").strip()
        lookup_seen = FEED_STATE.setdefault("_shrineCreateSignatureLookupSeen", {})
        now_mono = time.monotonic()
        for old_mint, seen_at in list(lookup_seen.items()):
            if now_mono - seen_at > 30.0:
                lookup_seen.pop(old_mint, None)
        if mint in lookup_seen:
            return False
        if shrine_create_signature_queue.full():
            FEED_STATE["shrineCreateSignatureLookupQueueDrops"] = int(
                FEED_STATE.get("shrineCreateSignatureLookupQueueDrops", 0)
            ) + 1
            return False
        try:
            shrine_create_signature_queue.put_nowait((dict(launch), int(time.time() * 1000)))
            lookup_seen[mint] = now_mono
            while len(lookup_seen) > 2048:
                lookup_seen.pop(next(iter(lookup_seen)))
            FEED_STATE["shrineCreateSignatureLookupQueued"] = int(
                FEED_STATE.get("shrineCreateSignatureLookupQueued", 0)
            ) + 1
            log.info(
                "[Sniper][PreLaunch] Shrine CREATE signature lookup queued protocol=%s mint=%s",
                str(launch.get("launchProtocol") or "")[:24], mint,
            )
            return True
        except asyncio.QueueFull:
            return False

    async def shrine_create_signature_lookup_worker() -> None:
        """Free-tier fallback: resolve the just-created mint's transaction signature via Solana RPC."""
        while True:
            launch, queued_at_ms = await shrine_create_signature_queue.get()
            try:
                mint = str(launch.get("mint") or "")
                event_at = int(launch.get("eventAt") or queued_at_ms)
                if int(time.time() * 1000) - event_at >= PRE_LAUNCH_FRESHNESS_MS:
                    FEED_STATE["shrineCreateSignatureLookupStaleDrops"] = int(
                        FEED_STATE.get("shrineCreateSignatureLookupStaleDrops", 0)
                    ) + 1
                    continue
                # Give the transaction-level stream a short chance to deliver the
                # signature first. The free new_token feed remains a no-key fallback.
                await asyncio.sleep(0.4)
                advanced_seen = FEED_STATE.get("_shrineAdvancedCreateSeenMints", {})
                seen_at = advanced_seen.get(mint) if isinstance(advanced_seen, dict) else None
                if isinstance(seen_at, (int, float)) and time.monotonic() - seen_at <= 5.0:
                    FEED_STATE["shrineCreateSignatureLookupAdvancedDedup"] = int(
                        FEED_STATE.get("shrineCreateSignatureLookupAdvancedDedup", 0)
                    ) + 1
                    continue
                signature_row = None
                expected_pool = _pre_launch_curve_address(launch)
                launch_protocol = str(launch.get("launchProtocol") or "").upper()
                # Preserve the existing Pump.fun free-feed fallback. Pump.fun
                # is confirmed by the canonical Pump curve proof downstream;
                # non-Pump launchpads require a transaction-level pool/program proof here.
                require_launchpad_proof = launch_protocol != "PUMPFUN"
                if (require_launchpad_proof
                        and (not expected_pool
                             or launch_protocol not in SHRINE_LAUNCHPAD_CREATE_PROGRAMS)):
                    FEED_STATE["shrineCreateSignatureLookupProofMisses"] = int(
                        FEED_STATE.get("shrineCreateSignatureLookupProofMisses", 0)
                    ) + 1
                    continue
                for attempt in range(3):
                    if int(time.time() * 1000) - event_at >= PRE_LAUNCH_FRESHNESS_MS:
                        break
                    async def _read_signature_history(address):
                        try:
                            return await asyncio.wait_for(
                                _solana_rpc_call(
                                    "getSignaturesForAddress",
                                    [address, {"limit": 10, "commitment": "confirmed"}],
                                ),
                                timeout=1.5,
                            )
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            return None

                    addresses = (
                        tuple(dict.fromkeys((mint, expected_pool)))
                        if require_launchpad_proof else (mint,)
                    )
                    histories = await asyncio.gather(
                        *(_read_signature_history(address) for address in addresses),
                        return_exceptions=True,
                    )
                    candidate_rows = []
                    for rows in histories:
                        if not isinstance(rows, list):
                            if isinstance(rows, asyncio.CancelledError):
                                raise rows
                            continue
                        for row_index, row in enumerate(rows):
                            if not isinstance(row, dict) or row.get("err") is not None:
                                continue
                            signature = str(row.get("signature") or "")
                            slot = row.get("slot")
                            block_time = row.get("blockTime")
                            if (not re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{80,100}", signature)
                                    or type(slot) is not int or slot <= 0
                                    or type(block_time) is not int):
                                continue
                            delta_ms = abs(block_time * 1000 - event_at)
                            if delta_ms <= 10_000:
                                candidate_rows.append((delta_ms, slot, row_index, signature))
                    candidates_by_signature = {}
                    for delta_ms, slot, row_index, signature in candidate_rows:
                        prior = candidates_by_signature.get(signature)
                        candidate = (delta_ms, slot, row_index, signature)
                        if prior is None or candidate < prior:
                            candidates_by_signature[signature] = candidate
                    candidates = sorted(
                        candidates_by_signature.values(),
                        key=lambda item: (item[0], item[1], item[2]),
                    )[:4]
                    if not require_launchpad_proof and candidates:
                        signature_row = candidates[0][3]
                        break

                    async def _read_candidate_transaction(signature):
                        try:
                            return await asyncio.wait_for(
                                fetch_confirmed_transaction(signature, attempts=1),
                                timeout=1.5,
                            )
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            return None

                    transactions = await asyncio.gather(
                        *(_read_candidate_transaction(candidate[3]) for candidate in candidates),
                        return_exceptions=True,
                    )
                    for candidate, transaction in zip(candidates, transactions):
                        if isinstance(transaction, asyncio.CancelledError):
                            raise transaction
                        _delta_ms, slot, _row_index, signature = candidate
                        if _shrine_create_transaction_matches_launchpad(
                            transaction, mint=mint, pool=expected_pool,
                            protocol=launch_protocol, slot=slot,
                        ):
                            signature_row = signature
                            break
                    if signature_row:
                        break
                    if attempt < 2:
                        await asyncio.sleep(0.25 * (attempt + 1))
                if not signature_row:
                    FEED_STATE["shrineCreateSignatureLookupMisses"] = int(
                        FEED_STATE.get("shrineCreateSignatureLookupMisses", 0)
                    ) + 1
                    FEED_STATE["shrineCreateSignatureLookupProofMisses"] = int(
                        FEED_STATE.get("shrineCreateSignatureLookupProofMisses", 0)
                    ) + 1
                    log.info(
                        "[Sniper][PreLaunch] Shrine CREATE signature lookup found no transaction "
                        "with matching mint/pool/program protocol=%s mint=%s pool=%s",
                        launch_protocol, mint, expected_pool[:48],
                    )
                    continue
                resolved = {
                    **launch, "signature": signature_row, "eventType": "create",
                    "txType": "create", "eventAt": event_at,
                }
                if _pre_launch_free_feed_create(resolved, "shrine"):
                    FEED_STATE["shrineCreateSignatureLookupResolved"] = int(
                        FEED_STATE.get("shrineCreateSignatureLookupResolved", 0)
                    ) + 1
                    log.info(
                        "[Sniper][PreLaunch] Shrine CREATE signature resolved protocol=%s mint=%s age_ms=%s",
                        str(launch.get("launchProtocol") or "")[:24], mint,
                        max(0, int(time.time() * 1000) - event_at),
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                FEED_STATE["shrineCreateSignatureLookupErrors"] = int(
                    FEED_STATE.get("shrineCreateSignatureLookupErrors", 0)
                ) + 1
                log.warning("[Sniper][PreLaunch] Shrine free CREATE signature lookup failed error=%s",
                            type(exc).__name__)
            finally:
                shrine_create_signature_queue.task_done()

    async def shrine_advanced_create_worker() -> None:
        """Receive transaction-level CREATE signatures for every supported Shrine launchpad."""
        backoff = 5
        last_slot = 0
        while True:
            await launch_enabled.wait()
            api_key = os.getenv("SHRINE_API_KEY", "").strip()
            if not api_key:
                FEED_STATE.update({
                    "shrineAdvancedCreateConnected": False,
                    "shrineAdvancedCreateStatus": "missing_shrine_api_key",
                })
                await asyncio.sleep(30)
                continue
            try:
                params = {
                    "key": api_key,
                    "protocols": "BONK,STONKFUN,METEORA_DBC",
                    "actions": "create",
                }
                if last_slot > 0:
                    params["sinceSlot"] = str(last_slot)
                url = "wss://sol.shrine.trade/api/stream/ws?" + urlencode(params)
                async with ClientSession(timeout=ClientTimeout(total=None)) as session:
                    async with session.ws_connect(
                        url, heartbeat=20,
                        receive_timeout=90, max_msg_size=1_000_000,
                    ) as ws:
                        FEED_STATE.update({
                            "shrineAdvancedCreateConnected": True,
                            "shrineAdvancedCreateStatus": "connected",
                            "shrineAdvancedCreateLastError": None,
                        })
                        log.info("[Sniper][PreLaunch] Shrine Advanced CREATE stream connected protocols=%s",
                                 ",".join(sorted(SHRINE_ADVANCED_CREATE_PROTOCOLS)))
                        backoff = 5
                        async for message in ws:
                            if message.type == WSMsgType.TEXT:
                                try:
                                    event = json.loads(message.data)
                                except (TypeError, ValueError):
                                    FEED_STATE["shrineAdvancedCreateMalformed"] = int(
                                        FEED_STATE.get("shrineAdvancedCreateMalformed", 0)
                                    ) + 1
                                    continue
                                if not isinstance(event, dict):
                                    continue
                                if event.get("type"):
                                    event_type = str(event.get("type"))
                                    if event_type == "lagged":
                                        FEED_STATE["shrineAdvancedCreateLagged"] = int(
                                            FEED_STATE.get("shrineAdvancedCreateLagged", 0)
                                        ) + 1
                                        log.warning("[Sniper][PreLaunch] Shrine Advanced stream reports lag; resuming from slot=%s",
                                                    last_slot)
                                    continue
                                slot = event.get("block")
                                if type(slot) is int and slot > last_slot:
                                    last_slot = slot
                                launch = normalize_shrine_advanced_create_event(event)
                                if launch is None:
                                    continue
                                FEED_STATE["shrineAdvancedCreateEventsSeen"] = int(
                                    FEED_STATE.get("shrineAdvancedCreateEventsSeen", 0)
                                ) + 1
                                FEED_STATE["shrineAdvancedCreateLastProtocol"] = launch["launchProtocol"]
                                FEED_STATE["shrineAdvancedCreateLastMint"] = launch["mint"]
                                if _pre_launch_free_feed_create(launch, "shrine"):
                                    seen_mints = FEED_STATE.setdefault("_shrineAdvancedCreateSeenMints", {})
                                    seen_mints[launch["mint"]] = time.monotonic()
                                    while len(seen_mints) > 2048:
                                        seen_mints.pop(next(iter(seen_mints)))
                                    FEED_STATE["shrineAdvancedCreateQueued"] = int(
                                        FEED_STATE.get("shrineAdvancedCreateQueued", 0)
                                    ) + 1
                            elif message.type in (WSMsgType.CLOSED, WSMsgType.CLOSE, WSMsgType.ERROR):
                                raise RuntimeError("shrine_advanced_create_socket_closed")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                FEED_STATE["shrineAdvancedCreateConnected"] = False
                FEED_STATE["shrineAdvancedCreateStatus"] = "reconnecting"
                FEED_STATE["shrineAdvancedCreateLastError"] = type(exc).__name__
                status = getattr(exc, "status", None)
                if status in {401, 403}:
                    FEED_STATE["shrineAdvancedCreateStatus"] = "plan_or_key_required"
                    log.error("[Sniper][PreLaunch] Shrine Advanced stream rejected credentials/plan http=%s; Live CREATE intake remains closed", status)
                    await asyncio.sleep(300)
                    continue
                log.warning("[Sniper][PreLaunch] Shrine Advanced CREATE stream disconnected error=%s retry=%ss",
                            type(exc).__name__, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)
            finally:
                FEED_STATE["shrineAdvancedCreateConnected"] = False

    async def pumpdev_trade_worker() -> None:
        """Discover new Pump.fun tokens only while Auto Sniper is enabled; then capture their trades."""
        nonlocal active_pumpdev_ws
        backoff = 30
        while True:
            await launch_enabled.wait()
            if not discovery_source_enabled(FEED_STATE, "new_launches", "pumpdev"):
                FEED_STATE.update({"pumpdevEnabled": False, "pumpdevConnected": False,
                                   "pumpdevStatus": "disabled_by_settings", "pumpdevSubscribedMints": 0})
                await asyncio.sleep(5)
                continue
            retry_delay = None
            source_guard_task = None
            configured_api_key = os.getenv("PUMPDEV_API_KEY", "").strip()
            api_key = _pumpdev_effective_api_key(configured_api_key)
            if configured_api_key and not api_key:
                log.info(
                    "[Sniper] PumpDev free-key quota is exhausted; using anonymous free tier "
                    "until 2026-12-20 UTC (5 live trade subscriptions)",
                )
            try:
                # Hold active tokens while they are producing trades, but rotate
                # quiet mints after 10 seconds so the anonymous tier can sample more
                # of the high-volume launch stream. A busy mint stays subscribed up
                # to the full 60-second Paper entry window.
                active = {}
                active_last_trade_at = {}
                pending = []
                known_quota_exhausted = bool(api_key and time.time() < PUMPDEV_CONFIRMED_QUOTA_RESET_UTC)
                trade_health = PumpDevTradeHealth(known_quota_exhausted)
                subscribed_new_tokens = False
                last_diagnostic_at = 0.0
                authenticated = not bool(api_key)
                subscription_limit = PUMPDEV_ANONYMOUS_SUBSCRIPTION_LIMIT
                async with ClientSession(timeout=ClientTimeout(total=None)) as session:
                    async with session.ws_connect("wss://pumpdev.io/ws", heartbeat=30, receive_timeout=600, max_msg_size=1_000_000) as ws:
                        active_pumpdev_ws = ws
                        FEED_STATE.update({"pumpdevEnabled": True, "pumpdevConnected": True,
                            "pumpdevStatus": "connected_anonymous" if not api_key else "authenticating",
                            "pumpdevLastError": None, "pumpdevSubscribedMints": 0, "pumpdevTradeStatus": "quota_exhausted_probe" if known_quota_exhausted else "awaiting_trades"})
                        if known_quota_exhausted:
                            log.info("[Sniper] PumpDev account quota confirmed exhausted; keep launch stream, trade probe every 180s until delivery resumes")
                        if api_key:
                            await ws.send_json({"method": "auth", "key": api_key})
                        else:
                            await ws.send_json({"method": "subscribeNewToken"})
                            subscribed_new_tokens = True

                        async def pumpdev_source_switch_guard():
                            while launch_enabled.is_set() and not ws.closed:
                                await asyncio.sleep(2)
                                if not discovery_source_enabled(FEED_STATE, "new_launches", "pumpdev"):
                                    await ws.close()
                                    return

                        source_guard_task = asyncio.create_task(
                            pumpdev_source_switch_guard(),
                            name="pumpdev-source-switch-guard",
                        )
                        async for message in ws:
                            if not launch_enabled.is_set() or not discovery_source_enabled(FEED_STATE, "new_launches", "pumpdev"):
                                await ws.close()
                                break
                            if message.type == WSMsgType.TEXT:
                                try:
                                    event = json.loads(message.data)
                                except (TypeError, ValueError):
                                    continue
                                if not isinstance(event, dict):
                                    continue
                                diagnostic_now = time.monotonic()
                                if diagnostic_now - last_diagnostic_at >= 60:
                                    last_diagnostic_at = diagnostic_now
                                    log.info(
                                        "[Sniper] PumpDev stream diagnostics active=%s pending=%s acks=%s "
                                        "trade_events_seen=%s rejected=%s persist_errors=%s tx_types=%s "
                                        "reject_reasons=%s notices=%s",
                                        len(active), len(pending),
                                        int(FEED_STATE.get("pumpdevAckCount", 0)),
                                        int(FEED_STATE.get("pumpdevTradeEventsSeen", 0)),
                                        int(FEED_STATE.get("pumpdevTradeEventsRejected", 0)),
                                        int(FEED_STATE.get("pumpdevTradePersistErrors", 0)),
                                        str(FEED_STATE.get("pumpdevTxTypeCounts", {}))[:240],
                                        str(FEED_STATE.get("pumpdevTradeRejectReasons", {}))[:240],
                                        int(FEED_STATE.get("pumpdevNoticeCount", 0)),
                                    )
                                if event.get("type") == "auth":
                                    status = str(event.get("status") or "").lower()
                                    if status == "error":
                                        FEED_STATE["pumpdevStatus"] = "auth_error"
                                        raise RuntimeError("PumpDev auth error")
                                    authenticated = status in {"ok", "free"}
                                    tier = str(event.get("tier") or "").strip().lower()
                                    subscription_limit = _pumpdev_safe_subscription_limit(bool(api_key), status, tier)
                                    FEED_STATE.update({"pumpdevEnabled": True, "pumpdevConnected": authenticated,
                                        "pumpdevStatus": "connected" if status == "ok" else "connected_free"})
                                    log.info(
                                        "[Sniper] PumpDev auth resolved status=%s tier=%s safe_subscription_limit=%s",
                                        status or "missing", tier or "unspecified", subscription_limit,
                                    )
                                    if not subscribed_new_tokens:
                                        await ws.send_json({"method": "subscribeNewToken"})
                                        subscribed_new_tokens = True
                                    continue
                                event_type = str(event.get("type") or "").lower()
                                if event_type == "subscribed":
                                    FEED_STATE["pumpdevAckCount"] = int(FEED_STATE.get("pumpdevAckCount", 0)) + 1
                                    ack_keys = event.get("keys") if isinstance(event.get("keys"), list) else None
                                    accepted = event.get("accepted") if isinstance(event.get("accepted"), (int, list, dict, bool)) else (len(ack_keys) if ack_keys is not None else None)
                                    ack = {
                                        "method": str(event.get("method") or "")[:64],
                                        "accepted": accepted,
                                        "keys": [str(key)[:64] for key in ack_keys[:25]] if ack_keys is not None else None,
                                        "dropped": event.get("dropped") if isinstance(event.get("dropped"), (int, list, dict, bool)) else None,
                                        "at": int(time.time() * 1000),
                                    }
                                    FEED_STATE["pumpdevLastAck"] = ack
                                    if ack["method"] == "subscribeTokenTrade":
                                        count = len(ack_keys) if ack_keys is not None else (accepted if isinstance(accepted, int) and not isinstance(accepted, bool) else int(accepted is True))
                                        trade_health.acknowledge(time.monotonic(), count)
                                    log.info("[Sniper] PumpDev subscription ack method=%s accepted=%s keys=%s dropped=%s",
                                             ack["method"], str(ack["accepted"])[:120], str(ack["keys"])[:240], str(ack["dropped"])[:120])
                                    continue
                                if event_type in {"notice", "error"}:
                                    FEED_STATE["pumpdevNoticeCount"] = int(FEED_STATE.get("pumpdevNoticeCount", 0)) + 1
                                    notice = {
                                        "type": event_type,
                                        "code": str(event.get("code") or "")[:80],
                                        "message": str(event.get("message") or event.get("error") or "")[:180],
                                        "accepted": event.get("accepted") if isinstance(event.get("accepted"), (int, list, dict, bool)) else None,
                                        "dropped": event.get("dropped") if isinstance(event.get("dropped"), (int, list, dict, bool)) else None,
                                        "at": int(time.time() * 1000),
                                    }
                                    FEED_STATE["pumpdevLastNotice"] = notice
                                    log.warning("[Sniper] PumpDev %s code=%s message=%s accepted=%s dropped=%s",
                                                event_type, notice["code"], notice["message"],
                                                str(notice["accepted"])[:120], str(notice["dropped"])[:120])
                                    continue
                                if event_type in {"connected", "connectionstatus"}:
                                    continue
                                # PumpDev documents every frame with a top-level "type" as
                                # a control frame; market events carry txType and no type.
                                # Do not count control frames as rejected trades.
                                if event.get("type"):
                                    log.debug("[Sniper] PumpDev control frame ignored type=%s",
                                              str(event.get("type"))[:64])
                                    continue
                                if not authenticated:
                                    continue
                                if event.get("txType") == "create":
                                    launch = _normalize_launch_event(event, source="pumpdev")
                                    if launch:
                                        _pre_launch_free_feed_create(launch, "pumpdev")
                                    mint = str(event.get("mint") or "").strip()
                                    if capture.enabled and not capture.register_launch(launch):
                                        continue
                                    if event.get("quoteContextResolved") is not False:
                                        shrine_metadata_gate.remember_launch_quote(mint, event.get("quoteMint"), time.monotonic())
                                    if enqueue_fresh_launch_mint(
                                        shrine_mint_queues[shrine_socket_shard_index(mint, len(shrine_mint_queues))], mint, int(time.time() * 1000), FEED_STATE
                                    ):
                                        FEED_STATE["shrineTradeQueued"] = int(FEED_STATE.get("shrineTradeQueued", 0)) + 1
                                    else:
                                        log.warning("[Sniper] Shrine rejected invalid launch mint; secondary subscription skipped")
                                    if os.getenv("PUMPPORTAL_API_KEY", "").strip():
                                        try:
                                            pumpportal_mint_queue.put_nowait((mint, int(time.time() * 1000)))
                                        except asyncio.QueueFull:
                                            log.warning("[Sniper] PumpPortal mint queue full; paid secondary subscription skipped")
                                    if launch:
                                        try:
                                            await persist_launch(launch)
                                            log.debug("[Sniper] PumpDev launch queued for batch persistence: %s", mint)
                                        except Exception as exc:
                                            FEED_STATE["pumpdevLastError"] = type(exc).__name__
                                            log.warning("[Sniper] PumpDev launch persist failed (%s)", type(exc).__name__)
                                    now_ms = int(time.time() * 1000)
                                    previously_degraded = trade_health.degraded
                                    degraded = trade_health.evaluate(time.monotonic())
                                    if degraded and not previously_degraded:
                                        FEED_STATE["pumpdevTradeStatus"] = "silent_probe"
                                        log.warning("[Sniper] PumpDev trade stream silent despite acknowledged subscriptions; retaining free launches, probing %s mints (quota or provider delivery not verified)", PUMPDEV_SILENT_PROBE_LIMIT)
                                    max_subs = subscription_limit
                                    if degraded:
                                        max_subs = trade_health.subscription_capacity(time.monotonic(), max_subs)
                                    if MINT_RE.fullmatch(mint) and mint not in active:
                                        _pumpdev_pending_add(pending, mint, now_ms, now_ms)
                                    expired = [
                                        key for key, started_ms in active.items()
                                        if capture.enabled and not capture.needs_subscription(key)
                                        or _pumpdev_subscription_should_rotate(
                                            started_ms,
                                            active_last_trade_at.get(key, started_ms),
                                            now_ms,
                                        ) and (not degraded or now_ms - started_ms >= PUMPDEV_SILENT_PROBE_ROTATE_MS)
                                    ]
                                    # Limit only a verified-silent trade lane, not the launch stream.
                                    retained = [key for key in active if key not in expired]
                                    if len(retained) > max_subs:
                                        expired.extend(sorted(retained, key=active.get)[:len(retained)-max_subs])
                                    if expired:
                                        await ws.send_json({"method": "unsubscribeTokenTrade", "keys": expired})
                                    for old_mint in expired:
                                        active.pop(old_mint, None)
                                        active_last_trade_at.pop(old_mint, None)
                                        helius_active_mints.pop(old_mint, None)
                                        helius_priority_mints.discard(old_mint)
                                        helius_mints_changed.set()
                                    while pending and len(active) < max_subs:
                                        next_item = _pumpdev_pending_take(pending, now_ms)
                                        if next_item is None:
                                            break
                                        next_mint, queued_at = next_item
                                        if not capture.needs_subscription(next_mint):
                                            continue
                                        active[next_mint] = now_ms
                                        active_last_trade_at[next_mint] = now_ms
                                        helius_active_mints[next_mint] = now_ms
                                        helius_mints_changed.set()
                                        await ws.send_json({"method": "subscribeTokenTrade", "keys": [next_mint]})
                                    FEED_STATE["pumpdevSubscribedMints"] = len(active)
                                    FEED_STATE["pumpdevPendingMints"] = len(pending)
                                    continue
                                tx_type = str(event.get("txType") or "").lower()
                                trade_mint = str(event.get("mint") or "").strip()
                                if (tx_type in {"buy", "sell"} and MINT_RE.fullmatch(trade_mint)
                                        and event.get("signature")):
                                    if trade_mint in active:
                                        active_last_trade_at[trade_mint] = int(time.time() * 1000)
                                    if trade_health.trade():
                                        log.info("[Sniper] PumpDev real trade delivery recovered; normal subscription capacity restored")
                                    FEED_STATE["pumpdevTradeStatus"] = "receiving"
                                    backoff = 30
                                tx_counts = FEED_STATE.setdefault("pumpdevTxTypeCounts", {})
                                tx_counts[tx_type or "missing"] = int(tx_counts.get(tx_type or "missing", 0)) + 1
                                FEED_STATE["pumpdevLastMarketEvent"] = {
                                    "txType": tx_type or None,
                                    "source": str(event.get("source") or "")[:24] or None,
                                    "mint": str(event.get("mint") or "")[:64] or None,
                                    "quoteMint": str(event.get("quoteMint") or "")[:48] or None,
                                    "hasSignature": bool(event.get("signature")),
                                    "hasQuoteAmount": event.get("quoteAmount") is not None,
                                    "hasQuoteAmountRaw": event.get("quoteAmountRaw") is not None,
                                    "hasSolAmount": event.get("solAmount") is not None,
                                    "hasTokenAmount": event.get("tokenAmount") is not None,
                                    "hasBondingReserves": event.get("vSolInBondingCurve") is not None and event.get("vTokensInBondingCurve") is not None,
                                    "quoteContextResolved": event.get("quoteContextResolved"),
                                    "at": int(time.time() * 1000),
                                }
                                if tx_type == "create_pool":
                                    launch = _normalize_launch_event(event, source="pumpdev")
                                    if launch:
                                        _pre_launch_free_feed_create(launch, "pumpdev")
                                    log.info("[Sniper] PumpDev lifecycle event routed to Pre-Launch only txType=%s mint=%s",
                                             tx_type, str(event.get("mint") or "")[:64])
                                    continue
                                if tx_type in {"complete", "migration", "migrate"}:
                                    log.info("[Sniper] PumpDev lifecycle event ignored for trade storage txType=%s mint=%s",
                                             tx_type, str(event.get("mint") or "")[:64])
                                    continue
                                FEED_STATE["pumpdevTradeEventsSeen"] = int(FEED_STATE.get("pumpdevTradeEventsSeen", 0)) + 1
                                normalized = _normalize_pumpdev_trade_event(event)
                                if not normalized:
                                    mint_value = str(event.get("mint") or "").strip()
                                    signature_value = str(event.get("signature") or "").strip()
                                    tx_value = str(event.get("txType") or "").lower()
                                    if tx_value not in {"buy", "sell"}:
                                        reason = "unsupported_tx_type"
                                    elif not MINT_RE.fullmatch(mint_value):
                                        reason = "invalid_mint"
                                    elif not signature_value:
                                        reason = "missing_signature"
                                    elif event.get("quoteMint") != PUMPDEV_SOL_MINT:
                                        reason = "quote_mint_not_sol"
                                    else:
                                        sol_value = _safe_number(event.get("solAmount"))
                                        if sol_value is None:
                                            sol_value = _safe_number(event.get("quoteAmount"))
                                        token_value = _safe_number(event.get("tokenAmount"))
                                        v_sol_value = _safe_number(event.get("vSolInBondingCurve"))
                                        v_tokens_value = _safe_number(event.get("vTokensInBondingCurve"))
                                        if str(event.get("source") or "").lower() == "pumpswap":
                                            v_sol_value = _safe_number(event.get("poolEffectiveQuoteReservesUi"))
                                            if v_sol_value is None:
                                                raw_quote = _safe_number(event.get("poolEffectiveQuoteReserves"))
                                                v_sol_value = raw_quote / 1_000_000_000 if raw_quote is not None else None
                                            v_tokens_value = _safe_number(event.get("poolBaseReservesUi"))
                                            if v_tokens_value is None:
                                                raw_base = _safe_number(event.get("poolBaseReserves"))
                                                v_tokens_value = raw_base / 1_000_000 if raw_base is not None else None
                                        if sol_value is None or sol_value <= 0:
                                            reason = "missing_or_invalid_sol_amount"
                                        elif token_value is None or token_value <= 0:
                                            reason = "missing_or_invalid_token_amount"
                                        elif v_sol_value is None or v_sol_value <= 0:
                                            reason = "missing_or_invalid_sol_reserves"
                                        elif v_tokens_value is None or v_tokens_value <= 0:
                                            reason = "missing_or_invalid_token_reserves"
                                        else:
                                            reason = "normalization_failed_other"
                                    reasons = FEED_STATE.setdefault("pumpdevTradeRejectReasons", {})
                                    reasons[reason] = int(reasons.get(reason, 0)) + 1
                                    FEED_STATE["pumpdevTradeEventsRejected"] = int(FEED_STATE.get("pumpdevTradeEventsRejected", 0)) + 1
                                    log.info("[Sniper] PumpDev trade rejected reason=%s txType=%s source=%s quoteMint=%s quoteResolved=%s",
                                             reason, tx_value[:16], str(event.get("source") or "")[:24],
                                             str(event.get("quoteMint") or "")[:48],
                                             str(event.get("quoteContextResolved"))[:8])
                                    continue
                                try:
                                    await persist_trade(normalized, "pumpdev")
                                    FEED_STATE["pumpdevLastError"] = None
                                except Exception as exc:
                                    FEED_STATE["pumpdevTradePersistErrors"] = int(FEED_STATE.get("pumpdevTradePersistErrors", 0)) + 1
                                    FEED_STATE["pumpdevLastError"] = type(exc).__name__
                                    log.warning("[Sniper] PumpDev persist failed (%s)", type(exc).__name__)
                            elif message.type == WSMsgType.ERROR:
                                raise ws.exception() or RuntimeError("PumpDev websocket error")
                            elif message.type in (WSMsgType.CLOSED, WSMsgType.CLOSE):
                                raise RuntimeError("PumpDev websocket closed")
                        if launch_enabled.is_set():
                            raise ConnectionError("PumpDev stream closed")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                FEED_STATE["pumpdevConnected"] = False
                FEED_STATE["pumpdevLastError"] = type(exc).__name__
                if launch_enabled.is_set() and not discovery_source_enabled(FEED_STATE, "new_launches", "pumpdev"):
                    FEED_STATE["pumpdevStatus"] = "disabled_by_settings"
                else:
                    FEED_STATE["pumpdevStatus"] = "reconnecting"
                    if launch_enabled.is_set():
                        retry_delay = float(backoff)
                        if getattr(exc, "status", None) == 429:
                            retry_delay = provider_retry_after_seconds((getattr(exc, "headers", None) or {}).get("Retry-After"), max(30, backoff))
                        log.warning("[Sniper] PumpDev disconnected (%s); retry in %.0fs", type(exc).__name__, retry_delay)
                        backoff = min(backoff * 2, 300)
            finally:
                if source_guard_task is not None:
                    source_guard_task.cancel()
                    await asyncio.gather(source_guard_task, return_exceptions=True)
                active_pumpdev_ws = None
                if discovery_source_enabled(FEED_STATE, "new_launches", "pumpdev"):
                    helius_active_mints.clear()
                    helius_mints_changed.set()
                FEED_STATE.update({"pumpdevConnected": False, "pumpdevSubscribedMints": 0,
                    "pumpdevStatus": "stopped" if not launch_enabled.is_set() else FEED_STATE.get("pumpdevStatus", "reconnecting")})
                if not launch_enabled.is_set():
                    FEED_STATE["pumpdevEnabled"] = False
            if retry_delay is not None and launch_enabled.is_set():
                await asyncio.sleep(retry_delay)

    async def worker() -> None:
        """Free PumpPortal launch discovery only; connect only while the website switch is enabled."""
        nonlocal active_launch_ws
        backoff = 5
        while True:
            await launch_enabled.wait()
            dispatcher_task = None
            expiry_tasks = set()
            connected_since = None
            retry_delay = None
            try:
                pumpportal_api_key = os.getenv("PUMPPORTAL_API_KEY", "").strip()
                uri = "wss://pumpportal.fun/api/data" + ("?" + urlencode({"api-key": pumpportal_api_key}) if pumpportal_api_key else "")
                timeout = ClientTimeout(total=None)
                async with ClientSession(timeout=timeout) as session:
                    async with session.ws_connect(
                        uri,
                        heartbeat=30,
                        receive_timeout=45,
                        max_msg_size=1_000_000,
                    ) as ws:
                        active_launch_ws = ws
                        connected_since = time.monotonic()
                        FEED_STATE.update({
                            "connected": True,
                            "connectedAt": int(time.time() * 1000),
                            "lastError": None,
                            "tradeStreamingEnabled": False,
                            "pumpPortalTradeEnabled": False,
                            "tradeStreamSource": None,
                            "subscribedMints": 0,
                        })
                        subscribed_mints = {}
                        FEED_STATE.update({"pumpPortalTradeEnabled": bool(pumpportal_api_key), "pumpPortalTradeConnected": bool(pumpportal_api_key), "pumpportalTradeStatus": "connected" if pumpportal_api_key else "launch_only_no_key", "pumpportalTradeLastError": None, "pumpportalTradeSubscriptions": 0})
                        log.info("[Sniper] PumpPortal websocket connected; trade fallback=%s", "enabled" if pumpportal_api_key else "launch-only (API key not configured)")
                        await ws.send_json({"method": "subscribeNewToken"})
                        await ws.send_json({"method": "subscribeMigration"})
                        async def pumpportal_subscription_dispatcher():
                            pending = []
                            while launch_enabled.is_set() and not ws.closed:
                                try:
                                    item = await asyncio.wait_for(
                                        pumpportal_mint_queue.get(), timeout=0.1 if pending else 1
                                    )
                                except asyncio.TimeoutError:
                                    item = None
                                while item is not None:
                                    mint, queued_at_ms = item
                                    pumpportal_mint_queue.task_done()
                                    if mint not in subscribed_mints and MINT_RE.fullmatch(mint):
                                        _pumpdev_pending_add(pending, mint, queued_at_ms, int(time.time() * 1000))
                                    try:
                                        item = pumpportal_mint_queue.get_nowait()
                                    except asyncio.QueueEmpty:
                                        item = None
                                now_ms = int(time.time() * 1000)
                                pending[:] = [
                                    (mint, queued_at_ms) for mint, queued_at_ms in pending
                                    if mint not in subscribed_mints
                                    and now_ms - queued_at_ms < PUMPDEV_PENDING_MINT_MAX_AGE_MS
                                ]
                                FEED_STATE["pumpportalTradePendingMints"] = len(pending)
                                # At capacity, keep bounded pending requests instead of
                                # silently dropping every mint until a slot expires.
                                if len(subscribed_mints) >= 20:
                                    continue
                                next_item = _pumpdev_pending_take(pending, now_ms)
                                if next_item is None:
                                    continue
                                mint, queued_at_ms = next_item
                                if not capture.needs_subscription(mint):
                                    continue
                                FEED_STATE["pumpportalTradePendingMints"] = len(pending)
                                try:
                                    await ws.send_json({"method": "subscribeTokenTrade", "keys": [mint]})
                                except Exception:
                                    # Ensure a dead dispatcher cannot leave discovery looking
                                    # connected while no trade subscriptions are being sent.
                                    try:
                                        await ws.close()
                                    except Exception:
                                        pass
                                    raise
                                subscribed_mints[mint] = time.monotonic()
                                FEED_STATE["pumpportalTradeSubscriptions"] = len(subscribed_mints)
                                async def expire_trade_subscription(target_mint, target_ws):
                                    await asyncio.sleep(60)
                                    if target_mint in subscribed_mints and not target_ws.closed:
                                        try:
                                            await target_ws.send_json({"method": "unsubscribeTokenTrade", "keys": [target_mint]})
                                        except Exception:
                                            pass
                                        subscribed_mints.pop(target_mint, None)
                                        FEED_STATE["pumpportalTradeSubscriptions"] = len(subscribed_mints)
                                expiry = asyncio.create_task(expire_trade_subscription(mint, ws))
                                expiry_tasks.add(expiry)
                                expiry.add_done_callback(expiry_tasks.discard)
                        dispatcher_task = asyncio.create_task(pumpportal_subscription_dispatcher())
                        FEED_STATE["pumpportalReconnectDelaySeconds"] = 0
                        async for message in ws:
                            if message.type == WSMsgType.TEXT:
                                try:
                                    payload = json.loads(message.data)
                                except (TypeError, ValueError):
                                    continue
                                if isinstance(payload, dict) and (
                                    payload.get("error") or payload.get("success") is False
                                ):
                                    FEED_STATE["lastError"] = "PUMPPORTAL_SUBSCRIPTION_ERROR"
                                    log.warning("[Sniper] PumpPortal launch subscription error")
                                    continue
                                tx_type = str(payload.get("txType") or "").lower()
                                if tx_type in {"buy", "sell"}:
                                    FEED_STATE["pumpportalTradeEventsSeen"] = int(FEED_STATE.get("pumpportalTradeEventsSeen", 0)) + 1
                                    normalized_trade = _normalize_pumpportal_trade_event(payload)
                                    if normalized_trade:
                                        try:
                                            await persist_trade(normalized_trade, "pumpportal")
                                            FEED_STATE["pumpportalTradeLastError"] = None
                                        except Exception as exc:
                                            FEED_STATE["pumpportalTradePersistErrors"] = int(FEED_STATE.get("pumpportalTradePersistErrors", 0)) + 1
                                            FEED_STATE["pumpportalTradeLastError"] = type(exc).__name__
                                            log.warning("[Sniper] PumpPortal trade persist failed (%s)", type(exc).__name__)
                                    else:
                                        log.debug("[Sniper] PumpPortal trade rejected by normalizer")
                                    continue
                                if not discovery_source_enabled(FEED_STATE, "new_launches", "pumpportal_launches"):
                                    continue
                                launch = _normalize_launch_event(payload, source="pumpportal")
                                if not launch:
                                    continue
                                _pre_launch_free_feed_create(launch, "pumpportal")
                                mint = launch["mint"]
                                if capture.enabled and not capture.register_launch(launch):
                                    continue
                                if payload.get("txType") == "create" and payload.get("quoteContextResolved") is not False:
                                    shrine_metadata_gate.remember_launch_quote(mint, payload.get("quoteMint"), time.monotonic())
                                if enqueue_fresh_launch_mint(
                                    shrine_mint_queues[shrine_socket_shard_index(mint, len(shrine_mint_queues))], mint, int(time.time() * 1000), FEED_STATE
                                ):
                                    FEED_STATE["shrineTradeQueued"] = int(FEED_STATE.get("shrineTradeQueued", 0)) + 1
                                else:
                                    log.warning("[Sniper] Shrine rejected invalid PumpPortal launch mint; secondary subscription skipped")
                                if pumpportal_api_key:
                                    try:
                                        pumpportal_mint_queue.put_nowait((mint, int(time.time() * 1000)))
                                    except asyncio.QueueFull:
                                        log.warning("[Sniper] PumpPortal mint queue full; paid secondary subscription skipped")
                                try:
                                    await persist_launch(launch)
                                    log.debug("[Sniper] Launch event queued for batch persistence: %s (%s)",
                                              launch["mint"], launch["eventType"])
                                except Exception as exc:
                                    FEED_STATE["lastError"] = type(exc).__name__
                                    log.warning("[Sniper] Could not store launch event (%s)", type(exc).__name__)
                            elif message.type == WSMsgType.ERROR:
                                raise ws.exception() or RuntimeError("PumpPortal websocket error")
                            elif message.type in (WSMsgType.CLOSED, WSMsgType.CLOSE):
                                raise RuntimeError("PumpPortal websocket closed")
                        if launch_enabled.is_set():
                            raise ConnectionError("pumpportal_stream_closed")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                FEED_STATE["connected"] = False
                if launch_enabled.is_set():
                    FEED_STATE["lastError"] = type(exc).__name__
                    status = getattr(exc, "status", None)
                    connected_seconds = time.monotonic() - connected_since if connected_since is not None else 0
                    retry_delay, backoff = _pumpportal_reconnect_delay(backoff, connected_seconds, status)
                    FEED_STATE["pumpportalReconnectDelaySeconds"] = retry_delay
                    # Do not print handshake exception strings that may contain API keys.
                    log.warning("[Sniper] PumpPortal launch stream disconnected (%s http=%s); retrying in %ss", type(exc).__name__, status or "-", retry_delay)
            finally:
                await _drain_pumpportal_session_tasks((dispatcher_task, *expiry_tasks))
                active_launch_ws = None
                FEED_STATE["connected"] = False
                FEED_STATE["pumpPortalTradeConnected"] = False
                FEED_STATE["pumpportalTradeSubscriptions"] = 0
                FEED_STATE["pumpportalTradeStatus"] = "stopped" if not launch_enabled.is_set() else "reconnecting"
                FEED_STATE["tradeStreamingEnabled"] = False
                FEED_STATE["pumpPortalTradeEnabled"] = False
                FEED_STATE["tradeStreamSource"] = None
                FEED_STATE["subscribedMints"] = 0
            # Clean up the old socket and all dispatcher/expiry tasks before
            # waiting or opening another connection.
            if retry_delay is not None and launch_enabled.is_set():
                await asyncio.sleep(retry_delay)

    async def dexscreener_active_worker() -> None:
        """Discover active Solana pairs from public DexScreener endpoints; no API key."""
        while True:
            await launch_enabled.wait()
            if not getattr(supabase_request, "db_available", lambda: True)():
                FEED_STATE["dexScreenerStatus"] = "paused_database_unavailable"
                await asyncio.sleep(15)
                continue
            if (not discovery_source_enabled(FEED_STATE, "dex_selection", "dexscreener_active")
                    or (capture.enabled and FEED_STATE.get("dexLiveCaptureEnabled") is not True)):
                FEED_STATE.update({"dexScreenerEnabled": False, "dexScreenerConnected": False,
                                   "dexScreenerStatus": "disabled_by_settings"})
                await asyncio.sleep(5)
                continue
            try:
                endpoints = [DEXSCREENER_PROFILES_URL]
                if discovery_source_enabled(FEED_STATE, "boost_listing", "dex_latest_boost"):
                    endpoints.append(DEXSCREENER_BOOSTS_LATEST_URL)
                if discovery_source_enabled(FEED_STATE, "boost_listing", "dex_top_boost"):
                    endpoints.append(DEXSCREENER_BOOSTS_TOP_URL)
                async with ClientSession(timeout=ClientTimeout(total=20)) as session:
                    discovered = []
                    for endpoint in endpoints:
                        async with session.get(endpoint, headers={"Accept": "application/json"}) as response:
                            if response.status == 429:
                                raise RuntimeError("DexScreener rate limit")
                            if response.status >= 400:
                                raise RuntimeError(f"DexScreener HTTP {response.status}")
                            payload = await response.json(content_type=None)
                        for mint in _dexscreener_discovery_mints(payload):
                            if mint not in discovered:
                                discovered.append(mint)
                    pairs_seen = 0
                    rejected = {}
                    best_by_mint = {}
                    for offset in range(0, min(len(discovered), 90), 30):
                        batch = discovered[offset:offset + 30]
                        if not batch:
                            continue
                        url = DEXSCREENER_TOKEN_BATCH_URL.format(",".join(batch))
                        async with session.get(url, headers={"Accept": "application/json"}) as response:
                            if response.status == 429:
                                raise RuntimeError("DexScreener pair lookup rate limit")
                            if response.status >= 400:
                                raise RuntimeError(f"DexScreener pair HTTP {response.status}")
                            pairs = await response.json(content_type=None)
                        pairs_seen += len(pairs) if isinstance(pairs, list) else 0
                        for pair in pairs if isinstance(pairs, list) else []:
                            item = _dexscreener_pair_activity(pair, rejected, max_move_pct=20.0)
                            if not item:
                                continue
                            prev = best_by_mint.get(item["mint"])
                            rank = (item["changeM5Pct"] * 1000) + (item["buysM5"] * 25) + (item["volumeH1Usd"] * 0.01) + (item["liquidityUsd"] * 0.002)
                            prev_rank = ((prev["changeM5Pct"] * 1000) + (prev["buysM5"] * 25) + (prev["volumeH1Usd"] * 0.01) + (prev["liquidityUsd"] * 0.002)) if prev else -1
                            if rank > prev_rank:
                                best_by_mint[item["mint"]] = item
                    ranked = sorted(
                        best_by_mint.values(),
                        key=lambda x: (x["buysM5"] + x["sellsM5"], x["volumeH1Usd"]),
                        reverse=True,
                    )[:50]
                    now_ms = int(time.time() * 1000)
                    # Warm only a handful of already-qualified conventional DEX
                    # pairs while live buys are armed; never queue Pump curves.
                    if not capture.enabled and launch_enabled.is_set() and live_execution_enabled() and live_buy_enabled():
                        for lp_item in ranked:
                            LP_GUARD.prewarm(lp_item["mint"], lp_item["dexId"], lp_item.get("pair"))
                    # Promote the strongest DEX pairs into Helius' independent
                    # mint-specific stream; PumpDev discovery is Pump-launch centric.
                    dex_helius_queued = 0
                    qualified_raw = [item for item in ranked if item["dexId"] in {"raydium","orca","meteora","pumpswap","pump-amm"}
                                     and item["liquidityUsd"] >= 1500 and item["volumeH1Usd"] >= 750
                                     and item["buysM5"] >= 1
                                     and item["buysM5"] >= max(1, item["sellsM5"]) * 1.25
                                     and 0.1 <= item["changeM5Pct"] <= 20][:12] if capture.enabled else ranked[:12]
                    if capture.enabled and live_execution_enabled() and live_buy_enabled():
                        for lp_item in qualified_raw:
                            LP_GUARD.prewarm(lp_item["mint"], lp_item["dexId"], lp_item.get("pair"))
                    for dex_item in qualified_raw:
                        dex_mint = dex_item["mint"]
                        if MINT_RE.fullmatch(dex_mint) and capture.add_dex(dex_mint):
                            helius_active_mints[dex_mint] = now_ms
                            helius_priority_mints.add(dex_mint)
                            dex_helius_queued += 1
                    if dex_helius_queued:
                        helius_mints_changed.set()
                    queued = 0
                    observations = []
                    for item in qualified_raw if capture.enabled else ranked:
                        event = {
                            "mint": item["mint"], "source": "dexscreener",
                            "signature": None, "name": item["name"], "symbol": item["symbol"],
                            "creator": None, "uri": None, "pool": item["pair"],
                            "eventType": "new_token", "txType": "new_token", "eventAt": now_ms,
                        }
                        try:
                            if not capture.enabled or item in qualified_raw:
                                await persist_launch(event)
                            if (item["dexId"] in {"raydium","orca","meteora","pumpswap","pump-amm"}
                                    and MINT_RE.fullmatch(item["pair"])
                                    and item["quoteMint"] in {
                                        DEXSCREENER_SOL_MINT,
                                        "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
                                    }):
                                observations.append({
                                    "mint": item["mint"], "pair_address": item["pair"],
                                    "dex_id": item["dexId"], "quote_mint": item["quoteMint"],
                                    "liquidity_usd": item["liquidityUsd"], "volume_h1_usd": item["volumeH1Usd"],
                                    "buys_m5": item["buysM5"], "sells_m5": item["sellsM5"],
                                    "change_m5_pct": item["changeM5Pct"],
                                    "market_cap_usd": item["marketCapUsd"],
                                })
                            # In signal-only mode a bounded top-twelve cohort provides the
                            # short window still required by the existing DEX last-mile gate.
                            if capture.enabled and (item not in qualified_raw or not capture.add_dex(item["mint"])):
                                continue
                            dex_queue = shrine_dex_mint_queues[shrine_socket_shard_index(item["mint"], len(shrine_dex_mint_queues))]
                            if item["dexId"] in {"raydium","orca","meteora","pumpswap","pump-amm"}:
                                if enqueue_fresh_launch_mint(dex_queue, item["mint"], now_ms, FEED_STATE):
                                    queued += 1
                            elif enqueue_fresh_launch_mint(shrine_mint_queues[shrine_socket_shard_index(item["mint"], len(shrine_mint_queues))], item["mint"], now_ms, FEED_STATE):
                                queued += 1
                            if os.getenv("PUMPPORTAL_API_KEY", "").strip():
                                try:
                                    pumpportal_mint_queue.put_nowait((item["mint"], now_ms))
                                except asyncio.QueueFull:
                                    pass
                        except Exception as exc:
                            log.warning("[Sniper] DexScreener candidate persist failed (%s)", type(exc).__name__)
                    if observations:
                        # The database RPC deliberately caps each payload at 25 rows.
                        # Split the expanded scanner result into valid bounded batches.
                        for batch_start in range(0, len(observations), 25):
                            try:
                                await supabase_request(
                                    "POST", "rpc/sniper_dex_signal_upsert_batch",
                                    payload={"p_rows": observations[batch_start:batch_start + 25]},
                                )
                            except Exception as exc:
                                log.warning("[Sniper] DEX observations batch unavailable (%s)", type(exc).__name__)
                    FEED_STATE.update({
                        "dexScreenerEnabled": True, "dexScreenerConnected": True,
                        "dexScreenerStatus": "connected_public",
                        "dexScreenerLastScanAt": now_ms, "dexScreenerLastError": None,
                        "dexScreenerPairsScanned": pairs_seen,
                        "dexScreenerCandidatesQueued": int(FEED_STATE.get("dexScreenerCandidatesQueued", 0)) + queued,
                        "dexScreenerHeliusQueued": int(FEED_STATE.get("dexScreenerHeliusQueued", 0)) + dex_helius_queued,
                    })
                    log.info(
                        "[Sniper] DexScreener scan pairs=%s active=%s queued=%s helius_priority=%s rejected=%s",
                        pairs_seen, len(ranked), queued, dex_helius_queued, rejected,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                FEED_STATE.update({
                    "dexScreenerEnabled": True, "dexScreenerConnected": False,
                    "dexScreenerStatus": "retrying", "dexScreenerLastError": type(exc).__name__,
                })
                log.warning("[Sniper] DexScreener scan failed (%s)", type(exc).__name__)
            await asyncio.sleep(20 if launch_enabled.is_set() else 5)

    async def paper_position_watchdog() -> None:
        """Check open Paper positions independently of incoming trade events."""
        while True:
            try:
                result = await supabase_request("POST", "rpc/sniper_paper_engine_sweep", payload={})
                if isinstance(result, dict) and result.get("ok"):
                    FEED_STATE["paperEngineLastSweepAt"] = int(time.time() * 1000)
                    FEED_STATE["paperEngineLastSweep"] = {
                        "checked": int(result.get("checked") or 0),
                        "updated": int(result.get("updated") or 0),
                        "closed": int(result.get("closed") or 0),
                    }
                    FEED_STATE["paperEngineStatus"] = "watchdog_active"
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                paused = any(marker in str(exc).lower() for marker in ("supabase network backoff active", "supabase timeout backoff active", "supabase temporarily unavailable"))
                FEED_STATE["paperEngineStatus"] = "paused" if paused else "watchdog_error"
                if paused:
                    log.debug("[Sniper] Paper position watchdog paused by shared Supabase circuit breaker")
                else:
                    log.warning("[Sniper] Paper position watchdog failed (%s)", type(exc).__name__)
            if FEED_STATE.get("paperEngineStatus") == "paused":
                await asyncio.sleep(60.0)
                continue
            try:
                watchdog_interval = float(os.getenv("SNIPER_PAPER_WATCHDOG_INTERVAL_SECONDS", "45.0"))
            except (TypeError, ValueError):
                watchdog_interval = 15.0
            await asyncio.sleep(min(120.0, max(30.0, watchdog_interval)))

    async def trade_history_pruner() -> None:
        await _run_trade_history_pruner(supabase_request)

    async def startup(application: web.Application) -> None:
        FEED_STATE.setdefault("_liveExitWakeEvent", asyncio.Event())
        FEED_STATE.setdefault("_liveEntryWakeEvent", asyncio.Event())
        application["sniper_feed_state"] = FEED_STATE
        application["sniper_rpc_health_probe_task"] = asyncio.create_task(
            probe_read_rpc_providers(), name="sniper-read-rpc-health-probe"
        )
        application["sniper_launch_feed_set_enabled"] = set_enabled
        application["sniper_launch_enabled"] = launch_enabled
        restored = await _restore_launch_monitoring_opt_in(supabase_request, launch_enabled)
        application["sniper_monitoring_sync_task"] = asyncio.create_task(
            _run_launch_monitoring_sync(set_enabled, launch_enabled)
        )
        application["sniper_live_trade_mark_task"] = asyncio.create_task(
            live_trade_mark_worker(), name="sniper-live-trade-price-marks"
        )
        application["sniper_first_buy_capture_task"] = asyncio.create_task(first_buy_capture_worker())
        application["sniper_first_launch_entry_task"] = asyncio.create_task(
            first_launch_event_worker(supabase_request, FEED_STATE, first_launch_entry_queue, launch_enabled),
            name="sniper-first-launch-event-worker",
        )
        application["sniper_live_position_subscription_task"] = asyncio.create_task(live_position_subscription_worker())
        application["sniper_trade_batch_persist_task"] = asyncio.create_task(
            _batch_persist_worker(trade_event_queue, "sniper_trade_upsert_batch", "trade"),
            name="sniper-trade-batch-persist",
        )
        application["sniper_launch_batch_persist_task"] = asyncio.create_task(
            _batch_persist_worker(launch_event_queue, "sniper_launch_upsert_batch", "launch"),
            name="sniper-launch-batch-persist",
        )
        # The DB Cron is only a slow fallback; start the bounded background
        # pruner regardless of monitoring or Paper mode.
        application["sniper_trade_history_pruner_task"] = asyncio.create_task(
            trade_history_pruner(), name="sniper-trade-history-pruner"
        )
        application["sniper_launch_feed_task"] = asyncio.create_task(worker())
        application["sniper_discovery_source_settings_task"] = asyncio.create_task(
            discovery_source_settings_worker(supabase_request, FEED_STATE)
        )
        async def _pre_launch_settings_loader():
            current = FEED_STATE.get("discoverySourceSettings")
            return current if isinstance(current, dict) else {}

        async def _pre_launch_create_observed(envelope):
            # Persist the raw CREATE identity before exposing it to any later worker.
            # This callback is observation-only; it never submits BUY orders.
            create = envelope["create"]
            attribution = envelope.get("source_attribution") or {}
            if (int(time.time()*1000) - int(envelope["received_at_ms"]) >= PRE_LAUNCH_FRESHNESS_MS
                    or not await _pre_launch_admission_available()):
                return
            if not capture.register_pre_launch({"mint": create.mint, "creator": create.creator,
                                                "eventAt": envelope["received_at_ms"], "eventType": "create"}):
                return
            enqueue_fresh_launch_mint(shrine_mint_queues[shrine_socket_shard_index(create.mint, len(shrine_mint_queues))],
                                      create.mint, int(time.time()*1000), FEED_STATE)
            async with priority_context("buy"):
                result = await supabase_request(
                    "POST", "rpc/sniper_pre_launch_create_upsert",
                    payload={
                        "p_mint": create.mint,
                        "p_creation_signature": create.signature,
                        "p_creation_slot": create.creation_slot,
                        "p_bonding_curve": create.bonding_curve or None,
                        "p_creator": create.creator or None,
                        "p_event_source": str(attribution.get("event_source") or "pumpdata"),
                        "p_received_at_ms": envelope.get("received_at_ms"),
                        "p_attribution": attribution,
                    },
                )
            if not isinstance(result, dict) or result.get("ok") is not True:
                FEED_STATE["preLaunchShredPersistErrors"] = int(FEED_STATE.get("preLaunchShredPersistErrors", 0)) + 1
                raise RuntimeError("pre_launch_create_persist_failed")
            FEED_STATE["preLaunchShredPersisted"] = int(FEED_STATE.get("preLaunchShredPersisted", 0)) + 1
            FEED_STATE["preLaunchShredLastPersistedMint"] = create.mint
            FEED_STATE["_preLaunchConfirmWakeEvent"].set()




        application["pre_launch_shredstream_task"] = asyncio.create_task(
            pre_launch_shredstream_worker(
                _pre_launch_settings_loader, FEED_STATE,
                on_create=_pre_launch_create_observed,
            ),
            name="sniper-pre-launch-shredstream",
        )
        application["pre_launch_confirmation_task"] = asyncio.create_task(
            pre_launch_confirmation_worker(supabase_request, FEED_STATE, _pre_launch_settings_loader, admission=_pre_launch_admission_available),
            name="sniper-pre-launch-confirmation",
        )
        application["pre_launch_entry_task"] = asyncio.create_task(
            pre_launch_entry_worker(
                supabase_request, FEED_STATE, _pre_launch_settings_loader, admission=_pre_launch_admission_available,
            ),
            name="sniper-pre-launch-entry",
        )
        application["pre_launch_free_feed_task"] = asyncio.create_task(
            _run_pre_launch_free_feed_worker(
                pre_launch_free_create_queue, _persist_pre_launch_free_feed_create,
                FEED_STATE, _pre_launch_settings_loader, admission=_pre_launch_admission_available,
            ),
            name="sniper-pre-launch-free-feed",
        )
        application["pre_launch_free_feed_task_2"] = asyncio.create_task(
            _run_pre_launch_free_feed_worker(
                pre_launch_free_create_queue, _persist_pre_launch_free_feed_create,
                FEED_STATE, _pre_launch_settings_loader, admission=_pre_launch_admission_available,
            ),
            name="sniper-pre-launch-free-feed-2",
        )
        application["shrine_advanced_create_task"] = asyncio.create_task(
            shrine_advanced_create_worker(), name="sniper-shrine-advanced-create",
        )
        application["shrine_create_signature_lookup_tasks"] = [
            asyncio.create_task(
                shrine_create_signature_lookup_worker(),
                name=f"sniper-shrine-create-signature-lookup-{index}",
            )
            for index in range(2)
        ]
        if _source_enabled("SNIPER_SOURCE_PUMPDEV", True):
            application["pumpdev_trade_feed_task"] = asyncio.create_task(pumpdev_trade_worker())
        else:
            FEED_STATE["pumpdevEnabled"] = False
            FEED_STATE["pumpdevStatus"] = "disabled_by_config"
            log.warning("[Sniper] PumpDev source disabled by SNIPER_SOURCE_PUMPDEV")
        if _source_enabled("SNIPER_SOURCE_DEXSCREENER_ACTIVE", True):
            application["dexscreener_active_feed_task"] = asyncio.create_task(dexscreener_active_worker())
        else:
            FEED_STATE["dexScreenerEnabled"] = False
            FEED_STATE["dexScreenerStatus"] = "disabled_by_config"
            log.warning("[Sniper] DexScreener active source disabled by SNIPER_SOURCE_DEXSCREENER_ACTIVE")
        if _source_enabled("SNIPER_SOURCE_SOCIAL_DISCOVERY", True):
            application["sniper_social_discovery_task"] = asyncio.create_task(
                social_discovery_worker(launch_enabled, supabase_request, shrine_dex_mint_queues,
                                        FEED_STATE, shard_count=len(shrine_dex_mint_queues), capture_policy=capture)
            )
        else:
            FEED_STATE["discoveryStatus"] = "disabled_by_config"
            log.warning("[Sniper] Social discovery disabled by SNIPER_SOURCE_SOCIAL_DISCOVERY")
        paper_runtime_enabled = _source_enabled("SNIPER_PAPER_RUNTIME_ENABLED", False)
        if paper_runtime_enabled:
            application["sniper_discovery_paper_task"] = asyncio.create_task(
                discovery_paper_worker(supabase_request)
            )
        if paper_runtime_enabled:
            application["shrine_paper_subscription_task"] = asyncio.create_task(
                paper_position_subscription_worker(launch_enabled, shrine_paper_mint_queues, supabase_request, FEED_STATE)
            )
        application["shrine_trade_feed_tasks"] = [
            asyncio.create_task(shrine_trade_worker(launch_enabled, shrine_mint_queues[index], supabase_request, shrine_feed_states[index], shrine_paper_mint_queues[index], shard_index=index, shard_count=len(shrine_mint_queues), position_state=FEED_STATE, dex_mint_queue=shrine_dex_mint_queues[index], metadata_gate=shrine_metadata_gate, on_trade_event=queue_live_mark_event, capture_policy=capture, capture_raw_trade=capture_raw_trade, position_mint_queue=position_mint_queues[index], on_new_token=_queue_shrine_create_signature_lookup), name=f"shrine-trade-shard-{index}")
            for index in range(len(shrine_mint_queues))
        ]
        application["shrine_trade_aggregate_task"] = asyncio.create_task(
            aggregate_shrine_feed_states(shrine_feed_states, FEED_STATE)
        )
        if _source_enabled("SNIPER_SOURCE_PUBLICNODE_YELLOWSTONE", True):
            application["publicnode_yellowstone_shadow_task"] = asyncio.create_task(
                publicnode_yellowstone_shadow_worker(launch_enabled, FEED_STATE)
            )
        else:
            FEED_STATE["publicnodeEnabled"] = False
            FEED_STATE["publicnodeStatus"] = "disabled_by_config"
            log.warning("[Sniper] PublicNode Yellowstone disabled by SNIPER_SOURCE_PUBLICNODE_YELLOWSTONE")
        if (not _source_enabled("SNIPER_HELIUS_CREDIT_SAVING", True)
                and _source_enabled("SNIPER_SOURCE_HELIUS", True)):
            application["helius_trade_feed_task"] = asyncio.create_task(
                helius_trade_worker(
                    launch_enabled, helius_active_mints, helius_mints_changed,
                    supabase_request, FEED_STATE, priority_mints=helius_priority_mints,
                    persist_trade_event=persist_trade,
                )
            )
        else:
            FEED_STATE["heliusEnabled"] = False
            FEED_STATE["heliusConnected"] = False
            FEED_STATE["heliusError"] = "disabled_by_config"
            log.info("[Sniper] Optional Helius trade stream disabled (credit-saving mode); execution RPC remains enabled")
        if paper_runtime_enabled:
            application["sniper_paper_watchdog_task"] = asyncio.create_task(paper_position_watchdog())
            application["sniper_paper_price_feed_task"] = asyncio.create_task(
                paper_price_mark_worker(supabase_request, FEED_STATE)
            )
        else:
            FEED_STATE["paperEngineStatus"] = "disabled_by_config"
            log.info("[Sniper] Paper-only workers disabled; LIVE entry, exits and reconciliation remain independent")
        application["sniper_live_price_feed_task"] = asyncio.create_task(
            live_price_mark_worker(supabase_request, FEED_STATE)
        )
        application["sniper_live_fill_reconciler_task"] = asyncio.create_task(
            live_fill_reconciliation_worker(supabase_request, FEED_STATE)
        )
        application["sniper_live_entry_task"] = asyncio.create_task(
            live_entry_worker(supabase_request, FEED_STATE, launch_enabled)
        )
        application["sniper_bitquery_metrics_task"] = asyncio.create_task(
            bitquery_candidate_metrics_worker(FEED_STATE)
        )
        application["sniper_live_exit_task"] = asyncio.create_task(
            live_exit_worker(supabase_request, FEED_STATE)
        )
        application["sniper_zombcash_repeat_buy_task"] = asyncio.create_task(
            zombcash_repeat_buy_worker(supabase_request, FEED_STATE)
        )
        application["sniper_live_parked_recovery_task"] = asyncio.create_task(
            parked_position_recovery_worker(supabase_request, FEED_STATE)
        )
        if restored:
            log.info("[Sniper] Restored launch monitoring from persisted Auto Sniper settings")
        else:
            log.info("[Sniper] Launch monitoring remains OFF (no enabled Auto Sniper user); position watchdogs run independently")

    async def cleanup(application: web.Application) -> None:
        monitoring_sync_task = application.get("sniper_monitoring_sync_task")
        retention_task = application.get("sniper_trade_history_pruner_task")
        live_trade_mark_task = application.get("sniper_live_trade_mark_task")
        source_settings_task = application.get("sniper_discovery_source_settings_task")
        pre_launch_shred_task = application.get("pre_launch_shredstream_task")
        pre_launch_confirmation_task = application.get("pre_launch_confirmation_task")
        pre_launch_entry_task = application.get("pre_launch_entry_task")
        pre_launch_free_feed_task = application.get("pre_launch_free_feed_task")
        pre_launch_free_feed_task_2 = application.get("pre_launch_free_feed_task_2")
        shrine_advanced_create_task = application.get("shrine_advanced_create_task")
        shrine_create_signature_lookup_tasks = application.get("shrine_create_signature_lookup_tasks", [])
        first_buy_task = application.get("sniper_first_buy_capture_task")
        first_launch_entry_task = application.get("sniper_first_launch_entry_task")
        position_subscription_task = application.get("sniper_live_position_subscription_task")
        trade_batch_task = application.get("sniper_trade_batch_persist_task")
        launch_batch_task = application.get("sniper_launch_batch_persist_task")
        task = application.get("sniper_launch_feed_task")
        trade_task = application.get("pumpdev_trade_feed_task")
        dex_task = application.get("dexscreener_active_feed_task")
        discovery_task = application.get("sniper_social_discovery_task")
        discovery_paper_task = application.get("sniper_discovery_paper_task")
        shrine_tasks = application.get("shrine_trade_feed_tasks", [])
        shrine_aggregate_task = application.get("shrine_trade_aggregate_task")
        shrine_paper_task = application.get("shrine_paper_subscription_task")
        watchdog_task = application.get("sniper_paper_watchdog_task")
        helius_task = application.get("helius_trade_feed_task")
        corto_task = application.get("corto_shadow_trade_feed_task")
        publicnode_task = application.get("publicnode_yellowstone_shadow_task")
        price_task = application.get("sniper_paper_price_feed_task")
        live_price_task = application.get("sniper_live_price_feed_task")
        fill_reconciler_task = application.get("sniper_live_fill_reconciler_task")
        live_entry_task = application.get("sniper_live_entry_task")
        bitquery_metrics_task = application.get("sniper_bitquery_metrics_task")
        live_exit_task = application.get("sniper_live_exit_task")
        zombcash_repeat_buy_task = application.get("sniper_zombcash_repeat_buy_task")
        parked_recovery_task = application.get("sniper_live_parked_recovery_task")
        await _cancel_and_await_tasks((
            retention_task, source_settings_task, live_trade_mark_task, monitoring_sync_task,
            first_buy_task, first_launch_entry_task, pre_launch_shred_task,
            pre_launch_confirmation_task, pre_launch_entry_task, pre_launch_free_feed_task,
            pre_launch_free_feed_task_2, shrine_advanced_create_task,
            *shrine_create_signature_lookup_tasks,
            position_subscription_task, trade_batch_task, launch_batch_task,
            task, trade_task, dex_task, discovery_task, discovery_paper_task,
            shrine_paper_task, shrine_aggregate_task, *shrine_tasks, helius_task, corto_task,
            publicnode_task, watchdog_task, price_task, live_price_task, fill_reconciler_task,
            live_entry_task, bitquery_metrics_task, live_exit_task, zombcash_repeat_buy_task, parked_recovery_task,
        ))

    async def list_launches(request: web.Request) -> web.Response:
        if request.headers.get("Origin", "") != allowed_origin:
            return web.json_response({"error": "Invalid website origin"}, status=403)
        try:
            limit = max(1, min(int(request.query.get("limit", "50")), 100))
        except (TypeError, ValueError):
            limit = 50
        try:
            launches = await supabase_request(
                "POST", "rpc/sniper_launch_list", payload={"p_limit": limit}
            )
            return web.json_response({
                "ok": True,
                "launches": launches if isinstance(launches, list) else [],
                "feed": {
                    "connected": bool(FEED_STATE["connected"]),
                    "connectedAt": FEED_STATE["connectedAt"],
                    "lastEventAt": FEED_STATE["lastEventAt"],
                    "lastTradeAt": FEED_STATE["lastTradeAt"],
                    "lastError": FEED_STATE["lastError"],
                    "received": int(FEED_STATE["received"]),
                    "tradesReceived": int(FEED_STATE["tradesReceived"]),
                    "tradeStreamingEnabled": bool(FEED_STATE["tradeStreamingEnabled"]),
                    "tradeStreamSource": FEED_STATE["tradeStreamSource"],
                    "subscribedMints": int(FEED_STATE["subscribedMints"]),
                    "heliusEnabled": bool(FEED_STATE["heliusEnabled"]),
                    "heliusConnected": bool(FEED_STATE["heliusConnected"]),
                    "heliusConnectedAt": FEED_STATE["heliusConnectedAt"],
                    "heliusError": FEED_STATE.get("heliusError"),
                    "heliusLastSignature": FEED_STATE["heliusLastSignature"],
                    "heliusPendingWrites": int(FEED_STATE.get("heliusPendingWrites", 0)),
                    "heliusPersistErrors": int(FEED_STATE.get("heliusPersistErrors", 0)),
                    "heliusMessagesReceived": int(FEED_STATE.get("heliusMessagesReceived", 0)),
                    "heliusTransactionsLookedUp": int(FEED_STATE.get("heliusTransactionsLookedUp", 0)),
                    "heliusLookupBudgetSkips": int(FEED_STATE.get("heliusLookupBudgetSkips", 0)),
                    "heliusTradesPersisted": int(FEED_STATE.get("heliusTradesPersisted", 0)),
                    "heliusTradesSkipped": int(FEED_STATE.get("heliusTradesSkipped", 0)),
                    "heliusBudget": FEED_STATE.get("heliusBudget"),
                    "paperEngineEnabled": bool(FEED_STATE["paperEngineEnabled"]),
                    "paperEngineStatus": FEED_STATE["paperEngineStatus"],
                    "paperEngineLastSweepAt": FEED_STATE.get("paperEngineLastSweepAt"),
                    "paperEngineLastSweep": FEED_STATE.get("paperEngineLastSweep"),
                    "paperPriceFeedStatus": FEED_STATE.get("paperPriceFeedStatus"),
                    "paperPriceFeedMints": int(FEED_STATE.get("paperPriceFeedMints", 0)),
                    "paperPriceFeedUpdated": int(FEED_STATE.get("paperPriceFeedUpdated", 0)),
                    "paperPriceFeedNoPair": int(FEED_STATE.get("paperPriceFeedNoPair", 0)),
                    "paperPriceFeedErrors": int(FEED_STATE.get("paperPriceFeedErrors", 0)),
                    "paperPriceFeedLastAt": FEED_STATE.get("paperPriceFeedLastAt"),
                    "paperPriceFeedError": FEED_STATE.get("paperPriceFeedError"),
                    "livePriceFeedStatus": FEED_STATE.get("livePriceFeedStatus"),
                    "livePriceFeedMints": int(FEED_STATE.get("livePriceFeedMints", 0)),
                    "livePriceFeedTotalMints": int(FEED_STATE.get("livePriceFeedTotalMints", 0)),
                    "livePriceFeedUpdated": int(FEED_STATE.get("livePriceFeedUpdated", 0)),
                    "livePriceFeedNoPair": int(FEED_STATE.get("livePriceFeedNoPair", 0)),
                    "livePriceFeedErrors": int(FEED_STATE.get("livePriceFeedErrors", 0)),
                    "livePriceFeedLastAt": FEED_STATE.get("livePriceFeedLastAt"),
                    "livePriceFeedError": FEED_STATE.get("livePriceFeedError"),
                    "livePriceEventQueueDepth": live_mark_event_queue.qsize(),
                    "livePriceEventQueueDrops": int(FEED_STATE.get("livePriceEventQueueDrops", 0)),
                    "livePriceEventStaleCacheDrops": int(FEED_STATE.get("livePriceEventStaleCacheDrops", 0)),
                    "livePriceEventInvalid": int(FEED_STATE.get("livePriceEventInvalid", 0)),
                    "livePriceEventErrors": int(FEED_STATE.get("livePriceEventErrors", 0)),
                    "livePriceEventMarks": int(FEED_STATE.get("livePriceEventMarks", 0)),
                    "livePriceEventLastLatencyMs": FEED_STATE.get("livePriceEventLastLatencyMs"),
                    "livePriceEventLastAt": FEED_STATE.get("livePriceEventLastAt"),
                    "livePriceEventExitWakeSignals": int(FEED_STATE.get("livePriceEventExitWakeSignals", 0)),
                    "liveFillReconcilerStatus": FEED_STATE.get("liveFillReconcilerStatus"),
                    "liveFillReconcilerLastAt": FEED_STATE.get("liveFillReconcilerLastAt"),
                    "liveFillReconcilerLastSweep": FEED_STATE.get("liveFillReconcilerLastSweep"),
                    "liveFillReconcilerLastError": FEED_STATE.get("liveFillReconcilerLastError"),
                    "liveEntryStatus": FEED_STATE.get("liveEntryStatus"),
                    "liveEntryLastAt": FEED_STATE.get("liveEntryLastAt"),
                    "liveEntryLastSweep": FEED_STATE.get("liveEntryLastSweep"),
                    "lpGuard": LP_GUARD.snapshot(),
                    "lpDexSkipped": FEED_STATE.get("lpDexSkipped"),
                    "liveEntryLastError": FEED_STATE.get("liveEntryLastError"),
                    "liveExitStatus": FEED_STATE.get("liveExitStatus"),
                    "liveExitLastAt": FEED_STATE.get("liveExitLastAt"),
                    "liveExitLastSweep": FEED_STATE.get("liveExitLastSweep"),
                    "liveExitLastError": FEED_STATE.get("liveExitLastError"),
                    "pumpdevEnabled": bool(FEED_STATE.get("pumpdevEnabled", False)),
                    "pumpdevConnected": bool(FEED_STATE.get("pumpdevConnected", False)),
                    "pumpdevStatus": FEED_STATE.get("pumpdevStatus", "disabled"),
                    "pumpdevTradeStatus": FEED_STATE.get("pumpdevTradeStatus", "unknown"),
                    "pumpdevSubscribedMints": int(FEED_STATE.get("pumpdevSubscribedMints", 0)),
                    "pumpdevLastError": FEED_STATE.get("pumpdevLastError"),
                    "pumpdevAckCount": int(FEED_STATE.get("pumpdevAckCount", 0)),
                    "pumpdevLastAck": FEED_STATE.get("pumpdevLastAck"),
                    "pumpdevNoticeCount": int(FEED_STATE.get("pumpdevNoticeCount", 0)),
                    "pumpdevLastNotice": FEED_STATE.get("pumpdevLastNotice"),
                    "pumpdevTradeEventsSeen": int(FEED_STATE.get("pumpdevTradeEventsSeen", 0)),
                    "pumpdevTradeEventsRejected": int(FEED_STATE.get("pumpdevTradeEventsRejected", 0)),
                    "pumpdevTxTypeCounts": FEED_STATE.get("pumpdevTxTypeCounts", {}),
                    "pumpdevLastMarketEvent": FEED_STATE.get("pumpdevLastMarketEvent"),
                    "pumpdevTradeRejectReasons": FEED_STATE.get("pumpdevTradeRejectReasons", {}),
                    "pumpdevTradePersistErrors": int(FEED_STATE.get("pumpdevTradePersistErrors", 0)),
                    "dexScreenerEnabled": bool(FEED_STATE.get("dexScreenerEnabled", False)),
                    "dexScreenerConnected": bool(FEED_STATE.get("dexScreenerConnected", False)),
                    "dexScreenerStatus": FEED_STATE.get("dexScreenerStatus", "disabled"),
                    "dexScreenerLastScanAt": FEED_STATE.get("dexScreenerLastScanAt"),
                    "dexScreenerLastError": FEED_STATE.get("dexScreenerLastError"),
                    "dexScreenerPairsScanned": int(FEED_STATE.get("dexScreenerPairsScanned", 0)),
                    "dexScreenerCandidatesQueued": int(FEED_STATE.get("dexScreenerCandidatesQueued", 0)),
                    "pumpportalTradeEnabled": bool(FEED_STATE.get("pumpPortalTradeEnabled", False)),
                    "pumpportalTradeConnected": bool(FEED_STATE.get("pumpPortalTradeConnected", False)),
                    "pumpportalTradeStatus": FEED_STATE.get("pumpportalTradeStatus", "disabled"),
                    "pumpportalTradeSubscriptions": int(FEED_STATE.get("pumpportalTradeSubscriptions", 0)),
                    "pumpportalTradeEventsSeen": int(FEED_STATE.get("pumpportalTradeEventsSeen", 0)),
                    "pumpportalTradePersistErrors": int(FEED_STATE.get("pumpportalTradePersistErrors", 0)),
                    "pumpportalTradeLastError": FEED_STATE.get("pumpportalTradeLastError"),
                    "cortoConnected": bool(FEED_STATE.get("cortoConnected", False)),
                    "cortoStatus": FEED_STATE.get("cortoStatus", "waiting"),
                    "cortoTradesSeen": int(FEED_STATE.get("cortoTradesSeen", 0)),
                    "cortoBuysSeen": int(FEED_STATE.get("cortoBuysSeen", 0)),
                    "cortoSellsSeen": int(FEED_STATE.get("cortoSellsSeen", 0)),
                    "cortoCreatesSeen": int(FEED_STATE.get("cortoCreatesSeen", 0)),
                    "cortoAvgProviderDelayMs": FEED_STATE.get("cortoAvgProviderDelayMs"),
                    "cortoLastProviderDelayMs": FEED_STATE.get("cortoLastProviderDelayMs"),
                    "publicnodeEnabled": bool(FEED_STATE.get("publicnodeEnabled", False)),
                    "publicnodeConnected": bool(FEED_STATE.get("publicnodeConnected", False)),
                    "publicnodeStatus": FEED_STATE.get("publicnodeStatus", "waiting_for_token"),
                    "publicnodeLastError": FEED_STATE.get("publicnodeLastError"),
                    "publicnodeEventsSeen": int(FEED_STATE.get("publicnodeEventsSeen", 0)),
                    "publicnodeBuysSeen": int(FEED_STATE.get("publicnodeBuysSeen", 0)),
                    "publicnodeSellsSeen": int(FEED_STATE.get("publicnodeSellsSeen", 0)),
                    "publicnodeCreatesSeen": int(FEED_STATE.get("publicnodeCreatesSeen", 0)),
                    "publicnodeMigrationsSeen": int(FEED_STATE.get("publicnodeMigrationsSeen", 0)),
                    "publicnodeLastLatencyMs": FEED_STATE.get("publicnodeLastLatencyMs"),
                    "publicnodeAvgLatencyMs": FEED_STATE.get("publicnodeAvgLatencyMs"),
                    "publicnodeLastSlot": FEED_STATE.get("publicnodeLastSlot"),
                    "publicnodeLastEventType": FEED_STATE.get("publicnodeLastEventType"),
                    "publicnodeLastEventAt": FEED_STATE.get("publicnodeLastEventAt"),
                    "shrineTradeEnabled": bool(FEED_STATE.get("shrineTradeEnabled", True)),
                    "shrineTradeConnected": bool(FEED_STATE.get("shrineTradeConnected", False)),
                    "shrineTradeStatus": FEED_STATE.get("shrineTradeStatus", "waiting"),
                    "shrineTradeSubscriptions": int(FEED_STATE.get("shrineTradeSubscriptions", 0)),
                    "shrineTradeEventsSeen": int(FEED_STATE.get("shrineTradeEventsSeen", 0)),
                    "shrineTradePersistErrors": int(FEED_STATE.get("shrineTradePersistErrors", 0)),
                    "shrineTradeLastError": FEED_STATE.get("shrineTradeLastError"),
                    "shrineTradeQueued": int(FEED_STATE.get("shrineTradeQueued", 0)),
                    "shrineTradeQueueDrops": int(FEED_STATE.get("shrineTradeQueueDrops", 0)),
                    "shrineTradeQueueExpired": int(FEED_STATE.get("shrineTradeQueueExpired", 0)),
                    "shrineTradeQueueDeferred": int(FEED_STATE.get("shrineTradeQueueDeferred", 0)),
                    "shrineTradeSubscriptionsSent": int(FEED_STATE.get("shrineTradeSubscriptionsSent", 0)),
                    "shrineTradeLastSubscriptionAt": FEED_STATE.get("shrineTradeLastSubscriptionAt"),
                    "shrineTradeLastSubscriptionMint": FEED_STATE.get("shrineTradeLastSubscriptionMint"),
                    "shrineTradeLastEventAt": FEED_STATE.get("shrineTradeLastEventAt"),
                    "shrineTradeLastEventMint": FEED_STATE.get("shrineTradeLastEventMint"),
                    "shrineTradeIngressLagLastMs": FEED_STATE.get("shrineTradeIngressLagLastMs"),
                    "shrineTradeIngressLagEwmaMs": FEED_STATE.get("shrineTradeIngressLagEwmaMs"),
                    "shrineTradeQueueDelayLastMs": FEED_STATE.get("shrineTradeQueueDelayLastMs"),
                    "shrineTradeQueueDelayEwmaMs": FEED_STATE.get("shrineTradeQueueDelayEwmaMs"),
                    "shrineTradePersistLastMs": FEED_STATE.get("shrineTradePersistLastMs"),
                    "firstBuyOnlyEnabled": FEED_STATE.get("firstBuyOnlyEnabled"),
                    "dexLiveCaptureEnabled": FEED_STATE.get("dexLiveCaptureEnabled"),
                    "firstBuySignalsCaptured": FEED_STATE.get("firstBuySignalsCaptured", 0),
                    "firstBuyAggregatorSnapshots": FEED_STATE.get("firstBuyAggregatorSnapshots", 0),
                    "firstBuyCaptureErrors": FEED_STATE.get("firstBuyCaptureErrors", 0),
                    "firstBuyQueueDrops": FEED_STATE.get("firstBuyQueueDrops", 0),
                    "firstLaunchFunnel": {
                        "counterScope": "process_lifetime",
                        "detected": int(FEED_STATE.get("firstLaunchEntryDetected", 0)),
                        "queued": int(FEED_STATE.get("firstLaunchEntryQueued", 0)),
                        "queueDrops": int(FEED_STATE.get("firstLaunchEntryQueueDrops", 0)),
                        "queueDepth": int(FEED_STATE.get("firstLaunchEntryQueueDepth", 0)),
                        "rpcEvents": int(FEED_STATE.get("firstLaunchWorkerEvents", 0)),
                        "passedFilters": int(FEED_STATE.get("firstLaunchWorkerCandidates", 0)),
                        "noCandidate": int(FEED_STATE.get("firstLaunchWorkerNoCandidate", 0)),
                        "queryErrors": int(FEED_STATE.get("firstLaunchWorkerQueryErrors", 0)),
                        "pausedSkips": int(FEED_STATE.get("firstLaunchWorkerSkippedPaused", 0)),
                        "databaseSkips": int(FEED_STATE.get("firstLaunchWorkerDatabaseSkips", 0)),
                        "gateSkips": int(FEED_STATE.get("firstLaunchWorkerGateSkips", 0)),
                        "missingDatabaseChecks": FEED_STATE.get("firstLaunchWorkerMissingDatabaseChecks", []),
                        "buyChecked": int(FEED_STATE.get("firstLaunchWorkerBuyChecked", 0)),
                        "buyOrdersAttempted": int(FEED_STATE.get("firstLaunchWorkerBuyOrdersAttempted", 0)),
                        "buySubmitted": int(FEED_STATE.get("firstLaunchWorkerBuySubmitted", 0)),
                        "buyConfirmed": int(FEED_STATE.get("firstLaunchWorkerBuyConfirmed", 0)),
                        "buyUnknown": int(FEED_STATE.get("firstLaunchWorkerBuyUnknown", 0)),
                        "buyFailed": int(FEED_STATE.get("firstLaunchWorkerBuyFailed", 0)),
                        "buyErrors": int(FEED_STATE.get("firstLaunchWorkerBuyErrors", 0)),
                        "deadlockRetries": int(FEED_STATE.get("firstLaunchWorkerDeadlockRetries", 0)),
                        "workerErrors": int(FEED_STATE.get("firstLaunchWorkerErrors", 0)),
                        "lastQueueToCandidateMs": FEED_STATE.get("firstLaunchWorkerLastQueueToCandidateMs"),
                    },
                    "discoveryFunnel": {
                        "counterScope": "latest_sweep_or_runtime_snapshot",
                        "sourceBreakdown": FEED_STATE.get("discoverySources", {}),
                        "gmgnAlerts": int((FEED_STATE.get("gmgnFastMetrics") or {}).get("alerts", 0)),
                        "gmgnSubscriptionsQueued": int((FEED_STATE.get("gmgnFastMetrics") or {}).get("new_subscriptions", 0)),
                        "gmgnStored": int((FEED_STATE.get("gmgnFastMetrics") or {}).get("stored", 0)),
                        "gmgnPairs": int((FEED_STATE.get("gmgnFastMetrics") or {}).get("market_pairs", 0)),
                        "discoveryMintsSeen": int(FEED_STATE.get("discoveryMintsSeen", 0)),
                        "discoveryCandidatesStored": int(FEED_STATE.get("discoveryCandidatesStored", 0)),
                        "discoverySubscriptionsQueued": int(FEED_STATE.get("discoverySubscriptionsQueued", 0)),
                        "dexPairsScanned": int(FEED_STATE.get("dexScreenerPairsScanned", 0)),
                        "dexCandidatesQueued": int(FEED_STATE.get("dexScreenerCandidatesQueued", 0)),
                    },
                    "marketTicksFiltered": FEED_STATE.get("marketTicksFiltered", 0),
                    "shrineTradePersistEwmaMs": FEED_STATE.get("shrineTradePersistEwmaMs"),
                    "shrineTradeFresh15": FEED_STATE.get("shrineTradeFresh15"),
                    "shrineTradeLate15": FEED_STATE.get("shrineTradeLate15"),
                    "shrineTradeTimestampMissing": FEED_STATE.get("shrineTradeTimestampMissing"),
                    "shrineTradeFutureTimestamp": FEED_STATE.get("shrineTradeFutureTimestamp"),
                    "shrineTradeQuoteWaitEwmaMs": FEED_STATE.get("shrineTradeQuoteWaitEwmaMs"),
                    "shrineTradeBackpressureEwmaMs": FEED_STATE.get("shrineTradeBackpressureEwmaMs"),
                    "shrineTradeLaneDepth": FEED_STATE.get("shrineTradeLaneDepth"),
                    "shrineTradeLaneBackpressure": FEED_STATE.get("shrineTradeLaneBackpressure"),
                    "shrineTradeLaneErrors": FEED_STATE.get("shrineTradeLaneErrors"),
                    "shrineTradeLaneDisconnectPending": FEED_STATE.get("shrineTradeLaneDisconnectPending"),
                    "shrineTradeMarketCapPresent": int(FEED_STATE.get("shrineTradeMarketCapPresent", 0)),
                    "shrineTradeMarketCapMissing": int(FEED_STATE.get("shrineTradeMarketCapMissing", 0)),
                    "shrineNewTokensDiscovered": int(FEED_STATE.get("shrineNewTokensDiscovered", 0)),
                    "shrineLaunchPersistErrors": int(FEED_STATE.get("shrineLaunchPersistErrors", 0)),
                    "shrineTradeQuietPreemptions": int(FEED_STATE.get("shrineTradeQuietPreemptions", 0)),
                    "shrineTradeStaleReconnects": int(FEED_STATE.get("shrineTradeStaleReconnects", 0)),
                    "shrineTradeInvalidEvents": int(FEED_STATE.get("shrineTradeInvalidEvents", 0)),
                    "shrineTradeLastInvalidReason": FEED_STATE.get("shrineTradeLastInvalidReason"),
                    "shrineTradeLastInvalidContext": FEED_STATE.get("shrineTradeLastInvalidContext"),
                    "shrinePaperMintTotal": int(FEED_STATE.get("shrinePaperMintTotal", 0)),
                    "shrinePaperMintsQueued": int(FEED_STATE.get("shrinePaperMintsQueued", 0)),
                    "shrinePaperMintOffset": int(FEED_STATE.get("shrinePaperMintOffset", 0)),
                    "shrinePaperMintQueueDrops": int(FEED_STATE.get("shrinePaperMintQueueDrops", 0)),
                    "shrinePaperMintLastError": FEED_STATE.get("shrinePaperMintLastError"),
                },
            })
        except Exception:
            log.exception("[Sniper] Launch feed lookup failed")
            return web.json_response({"error": "Launch feed is temporarily unavailable"}, status=502)

    app.router.add_get("/api/sniper/launches", list_launches)
    app.on_startup.append(startup)
    app.on_cleanup.append(cleanup)
