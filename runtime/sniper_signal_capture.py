"""Bounded, purpose-specific market trade capture; no network calls in the hot path."""
from __future__ import annotations

from collections import OrderedDict
import math
import re
import time

MINT_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
FIRST_BUY_MAX_AGE_MS = 25_000
LAUNCH_MAX_AGE_MS = 60_000
DEX_WINDOW_MS = 45_000
DEX_MAX_TOTAL_WINDOW_MS = 180_000
MAX_TRACKED = 4096


class SignalCapturePolicy:
    """First external BUY for new launches; short raw window only for active DEX and positions.

    The mode is enabled by a database-backed deployment flag. A restart may
    rediscover a mint; the server uses a one-per-mint idempotency key.
    A small first purchase consumes the first-buy signal too, so a later
    purchase is never misrepresented as the first one.
    """
    def __init__(self, state, source_enabled, *, now_ms=None,
                 dex_max_window_ms=DEX_MAX_TOTAL_WINDOW_MS):
        self.state = state
        self.source_enabled = source_enabled
        self.now_ms = now_ms or (lambda: int(time.time() * 1000))
        self.dex_max_window_ms = max(DEX_WINDOW_MS, int(dex_max_window_ms))
        self.launches = OrderedDict()
        self.first = OrderedDict()
        self.dex = OrderedDict()
        self.dex_started_at = OrderedDict()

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

    def sync_dex_shortlist(self, mints):
        """Keep raw subscriptions only for the current bounded DEX shortlist."""
        keep = {str(mint) for mint in mints if MINT_RE.fullmatch(str(mint or ""))}
        for mint in set(self.dex_started_at) | set(self.dex):
            if mint not in keep:
                self.dex_started_at.pop(mint, None)
                self.dex.pop(mint, None)

    def add_dex(self, mint, source="dexscreener_active"):
        if not self.enabled:
            return True
        mint = str(mint or "")
        if not (self.state.get("dexLiveCaptureEnabled") is True
                and self.source_enabled(self.state, "dex_selection", source)
                and MINT_RE.fullmatch(mint)):
            return False
        now = self.now_ms()
        started_at = self.dex_started_at.get(mint)
        if started_at is None:
            self._put(self.dex_started_at, mint, now)
            started_at = now
        elif now - int(started_at) >= self.dex_max_window_ms:
            # A continuously ranked mint cannot keep raw capture alive forever.
            self.dex.pop(mint, None)
            return False
        deadline = min(now + DEX_WINDOW_MS, int(started_at) + self.dex_max_window_ms)
        self._put(self.dex, mint, (deadline, source))
        return True

    def _position(self, mint):
        # Never discard the last known position snapshot just because the DB is degraded.
        return mint in self.state.get("_shrineProtectedMints", ())

    def _dex_active(self, mint):
        deadline, source = self.dex.get(mint, (0, None))
        now = self.now_ms()
        if deadline < now:
            self.dex.pop(mint, None)
            return False
        return (self.state.get("dexLiveCaptureEnabled") is True
                and self.source_enabled(self.state, "dex_selection", source))

    def needs_subscription(self, mint):
        if not self.enabled:
            return True
        if self._position(mint) or self._dex_active(mint):
            return True
        launch = self.launches.get(mint)
        return bool(launch and mint not in self.first and self._source_on(launch)
                    and self.now_ms() - int(launch["eventAt"]) <= LAUNCH_MAX_AGE_MS)

    def raw_wanted(self, mint):
        return not self.enabled or self._position(mint) or self._dex_active(mint)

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
        return {"launch": dict(launch), "trade": dict(event)}

