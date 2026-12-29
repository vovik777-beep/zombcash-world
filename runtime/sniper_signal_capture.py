"""Bounded, purpose-specific market trade capture; no network calls in the hot path."""
from __future__ import annotations

from collections import OrderedDict
import asyncio
import math
import re
import time

MINT_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
FIRST_BUY_MAX_AGE_MS = 25_000
FIRST_BUY_CAPTURE_WINDOW_MS = 4_000
LAUNCH_MAX_AGE_MS = 60_000
DEX_WINDOW_MS = 45_000
DEX_MAX_ACTIVE_MINTS = 12
MAX_TRACKED = 4096
PRE_LAUNCH_WINDOW_MS = 30_000
PRE_LAUNCH_MAX_MINTS = 16
PRE_LAUNCH_MAX_BUYS = 64
PRE_LAUNCH_MAX_SELLS = 64


def wake_exit_for_persisted_sells(state, events, *, now_ms=None, monotonic=None):
    """Coalesced hint after durable SELL ticks for known live positions only.

    Risk and order admission remain in the exit worker. No network/DB calls.
    """
    if not isinstance(state, dict):
        return False
    wake = state.get("_liveExitWakeEvent")
    protected = state.get("_shrineProtectedMints", ())
    if not isinstance(wake, asyncio.Event) or not protected:
        return False
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    monotonic = time.monotonic() if monotonic is None else monotonic
    last = state.get("_persistedSellWakeAt")
    if last is not None and monotonic - last < 1.0:
        return False
    for event in events:
        if (not isinstance(event, dict) or event.get("mint") not in protected
                or str(event.get("side") or "").lower() != "sell"
                or not event.get("signature")):
            continue
        try:
            stamp = int(event.get("eventAt") or 0)
        except (TypeError, ValueError, OverflowError):
            continue
        if not now_ms - 5000 <= stamp <= now_ms:
            continue
        state["_persistedSellWakeAt"] = monotonic
        state["livePersistedSellWakeSignals"] = int(state.get("livePersistedSellWakeSignals", 0)) + 1
        wake.set()
        return True
    return False


class SignalCapturePolicy:
    """First external BUY for new launches; short raw window only for active DEX and positions.

    The mode is enabled by a database-backed deployment flag. A restart may
    rediscover a mint; the server uses a one-per-mint idempotency key.
    A small first purchase consumes the first-buy signal too, so a later
    purchase is never misrepresented as the first one.
    """
    def __init__(self, state, source_enabled, *, now_ms=None):
        self.state = state
        self.source_enabled = source_enabled
        self.now_ms = now_ms or (lambda: int(time.time() * 1000))
        self.launches = OrderedDict()
        self.first = OrderedDict()
        self.first_buy_window_until = OrderedDict()
        self.first_window_signatures = OrderedDict()
        self.dex = OrderedDict()
        self.pre_launch = OrderedDict()
        self.pre_launch_sells = OrderedDict()

    @property
    def enabled(self):
        return self.state.get("firstBuyOnlyEnabled") is True

    def _put(self, mapping, key, value):
        mapping[key] = value
        mapping.move_to_end(key)
        while len(mapping) > MAX_TRACKED:
            mapping.popitem(last=False)

    def _source_on(self, launch):
        source = {"pumpdev": "pumpdev", "pumpportal": "pumpportal_launches",
                  "shrine": None}.get(launch.get("source"))
        return self.source_enabled(self.state, "new_launches", source)

    def register_launch(self, launch):
        if not self.enabled:
            return True
        if not isinstance(launch, dict) or launch.get("source") not in {"pumpdev", "pumpportal", "shrine"}:
            return False
        mint = str(launch.get("mint") or "")
        creator = str(launch.get("creator") or "")
        if launch.get("eventType") in {"complete", "migration", "migrate"}:
            return self._position(mint)
        try:
            observed = int(launch["eventAt"])
        except (KeyError, ValueError, TypeError, OverflowError):
            return False
        now = self.now_ms()
        if (not MINT_RE.fullmatch(mint) or not MINT_RE.fullmatch(creator)
                or launch.get("eventType") not in {"create", "new_token"}
                or not now - LAUNCH_MAX_AGE_MS <= observed <= now + 2_000
                or not self._source_on(launch)):
            return False
        # Never reset an observed first-buy claim on a duplicate launch from another provider.
        if mint not in self.launches:
            self._put(self.launches, mint, dict(launch))
        return mint not in self.first

    def add_dex(self, mint, source="dexscreener_active"):
        if not self.enabled:
            return True
        if not (self.state.get("dexLiveCaptureEnabled") is True
                and self.source_enabled(self.state, "dex_selection", source)
                and MINT_RE.fullmatch(str(mint or ""))):
            return False
        now = self.now_ms()
        for key, (deadline, _) in list(self.dex.items()):
            if deadline < now:
                self.dex.pop(key, None)
        if mint in self.dex:
            # Repeated samples do not prolong the bounded raw tape window.
            return self._dex_active(mint)
        if len(self.dex) >= DEX_MAX_ACTIVE_MINTS:
            return False
        self._put(self.dex, mint, (now + DEX_WINDOW_MS, source))
        return True

    def _position(self, mint):
        # Never discard the last known position snapshot just because the DB is degraded.
        return mint in self.state.get("_shrineProtectedMints", ())

    def _dex_active(self, mint):
        deadline, source = self.dex.get(mint, (0, None))
        return (deadline >= self.now_ms() and self.state.get("dexLiveCaptureEnabled") is True
                and self.source_enabled(self.state, "dex_selection", source))

    def first_buy_window_open(self, mint):
        """Keep capturing a launch through the full first-buy analysis window."""
        deadline = self.first_buy_window_until.get(str(mint or ""), 0)
        return bool(deadline and self.now_ms() <= deadline)

    def claim_first_window_buy(self, event):
        """Return true once for each distinct BUY signature inside the first-buy window."""
        if not self.enabled or not isinstance(event, dict) or str(event.get("side") or "").lower() != "buy":
            return False
        mint = str(event.get("mint") or "")
        signature = str(event.get("signature") or "")
        launch = self.launches.get(mint)
        trader = str(event.get("trader") or "")
        try:
            event_at = int(event.get("eventAt"))
        except (TypeError, ValueError, OverflowError):
            return False
        deadline = self.first_buy_window_until.get(mint, 0)
        first_buy_at = deadline - FIRST_BUY_CAPTURE_WINDOW_MS if deadline else 0
        if (not signature or not MINT_RE.fullmatch(mint) or not MINT_RE.fullmatch(trader)
                or not launch or trader == str(launch.get("creator") or "")
                or not self.first_buy_window_open(mint)
                or not first_buy_at <= event_at <= deadline):
            return False
        signatures = self.first_window_signatures.get(mint)
        if signatures is None:
            signatures = set()
            self._put(self.first_window_signatures, mint, signatures)
        if signature in signatures:
            return False
        if len(signatures) >= 32:
            return False
        signatures.add(signature)
        return True

    def _pre_launch_on(self):
        settings = self.state.get("discoverySourceSettings")
        branch = settings.get("pre_launch_entry") if isinstance(settings, dict) else None
        return (isinstance(branch, dict) and branch.get("enabled") is True
                and not (self.state.get("preLaunchAdmissionAvailable") is False
                         and time.monotonic() < self.state.get("_preLaunchAdmissionUntil", 0)))

    def register_pre_launch(self, launch):
        """At most 16 CREATE mints, 30s from actual event; never extend on duplicate."""
        if not self.enabled:
            return True  # legacy capture already covers this, do not expand it
        if not self._pre_launch_on() or not isinstance(launch, dict):
            return False
        mint, creator = str(launch.get("mint") or ""), str(launch.get("creator") or "")
        if (not MINT_RE.fullmatch(mint) or not MINT_RE.fullmatch(creator)
                or launch.get("eventType") not in {"create", "new_token"}):
            return False
        try:
            event_at = int(launch["eventAt"])
        except (KeyError, TypeError, ValueError, OverflowError):
            return False
        now = self.now_ms()
        if not now - PRE_LAUNCH_WINDOW_MS <= event_at <= now + 2_000:
            return False
        for old in list(self.pre_launch):
            if self.pre_launch[old][0] < now:
                self.pre_launch.pop(old, None)
                self.pre_launch_sells.pop(old, None)
        if mint in self.pre_launch:
            return True
        if len(self.pre_launch) >= PRE_LAUNCH_MAX_MINTS:
            self.state["preLaunchMarketWindowLimitDrops"] = int(self.state.get("preLaunchMarketWindowLimitDrops", 0)) + 1
            return False
        self.pre_launch[mint] = (min(now,event_at)+PRE_LAUNCH_WINDOW_MS, creator, set())
        return True

    def pre_launch_window_open(self, mint):
        item = self.pre_launch.get(mint)
        return bool(self._pre_launch_on() and item and item[0] >= self.now_ms())

    def pre_launch_buy_wanted(self, event, *, claim=False):
        """Only independent BUY ticks for a registered fresh CREATE; no SELL tape."""
        if not isinstance(event, dict) or event.get("side") != "buy":
            return False
        mint, trader = str(event.get("mint") or ""), str(event.get("trader") or "")
        signature = str(event.get("signature") or "")
        if not self.pre_launch_window_open(mint) or not MINT_RE.fullmatch(trader) or not signature:
            return False
        deadline, creator, signatures = self.pre_launch[mint]
        try:
            event_at = int(event["eventAt"])
            values = [float(event[k]) for k in ("solAmount","tokenAmount","priceSol")]
        except (KeyError, TypeError, ValueError, OverflowError):
            return False
        if (trader == creator or not all(math.isfinite(v) and v>0 for v in values)
                or not deadline-PRE_LAUNCH_WINDOW_MS <= event_at <= deadline
                or not self.now_ms()-5_000 <= event_at <= self.now_ms()+2_000):
            return False
        if not claim:
            return signature in signatures
        if signature in signatures or len(signatures) >= PRE_LAUNCH_MAX_BUYS:
            return False
        signatures.add(signature)
        self.state["preLaunchMarketBuysCaptured"] = int(self.state.get("preLaunchMarketBuysCaptured", 0)) + 1
        return True

    def pre_launch_trade_wanted(self, event, *, claim=False):
        """Capture independent buys AND sell pressure for only registered CREATEs."""
        if not isinstance(event, dict) or event.get("side") != "sell":
            return self.pre_launch_buy_wanted(event, claim=claim)
        mint, trader = str(event.get("mint") or ""), str(event.get("trader") or "")
        signature = str(event.get("signature") or "")
        if not self.pre_launch_window_open(mint) or not MINT_RE.fullmatch(trader) or not signature:
            return False
        deadline, _, _ = self.pre_launch[mint]
        try:
            event_at = int(event["eventAt"])
            values = [float(event[k]) for k in ("solAmount","tokenAmount","priceSol")]
        except (KeyError, TypeError, ValueError, OverflowError):
            return False
        if (not all(math.isfinite(v) and v > 0 for v in values)
                or not deadline-PRE_LAUNCH_WINDOW_MS <= event_at <= deadline
                or not self.now_ms()-5_000 <= event_at <= self.now_ms()+2_000):
            return False
        signatures = self.pre_launch_sells.setdefault(mint, set())
        if not claim:
            return signature in signatures
        if signature in signatures or len(signatures) >= PRE_LAUNCH_MAX_SELLS:
            return False
        signatures.add(signature)
        self.state["preLaunchMarketSellsCaptured"] = int(self.state.get("preLaunchMarketSellsCaptured", 0)) + 1
        return True

    def needs_subscription(self, mint):
        if not self.enabled:
            return True
        if self._position(mint) or self._dex_active(mint) or self.first_buy_window_open(mint) or self.pre_launch_window_open(mint):
            return True
        launch = self.launches.get(mint)
        return bool(launch and mint not in self.first and self._source_on(launch)
                    and self.now_ms() - int(launch["eventAt"]) <= LAUNCH_MAX_AGE_MS)

    def raw_wanted(self, mint):
        return (not self.enabled or self._position(mint) or self._dex_active(mint)
                or self.first_buy_window_open(mint))

    def first_buy(self, event):
        """Claim first valid independent BUY before any amount/quality threshold."""
        if not self.enabled or not isinstance(event, dict):
            return None
        mint = str(event.get("mint") or "")
        launch = self.launches.get(mint)
        if not launch or not self._source_on(launch) or mint in self.first:
            return None
        if event.get("side") != "buy" or not MINT_RE.fullmatch(str(event.get("trader") or "")):
            return None
        if event["trader"] == launch["creator"] or not event.get("signature"):
            return None
        try:
            event_at = int(event["eventAt"])
            now = self.now_ms()
            amounts = [float(event[k]) for k in ("solAmount", "tokenAmount", "priceSol")]
        except (KeyError, ValueError, TypeError, OverflowError):
            return None
        if (not all(math.isfinite(v) and v > 0 for v in amounts)
                or not now - FIRST_BUY_MAX_AGE_MS <= event_at <= now + 2_000
                or not int(launch["eventAt"]) <= event_at <= int(launch["eventAt"]) + LAUNCH_MAX_AGE_MS):
            return None
        self._put(self.first, mint, str(event["signature"]))
        self._put(self.first_buy_window_until, mint, event_at + FIRST_BUY_CAPTURE_WINDOW_MS)
        self._put(self.first_window_signatures, mint, {str(event["signature"])})
        return {"launch": dict(launch), "trade": dict(event)}

