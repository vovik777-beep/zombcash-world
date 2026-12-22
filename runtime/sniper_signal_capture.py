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
MAX_TRACKED = 4096


class SignalCapturePolicy:
    """First independent BUY per wallet and mint; bounded capture for new launches.

    Each wallet's earliest BUY is a separate signal. A small first purchase
    consumes that wallet's claim; another wallet may still produce its own
    first-entry signal for the same mint. Canonical ordering may replace a
    later observation, but unknown ordering never promotes a later buy.
    """
    def __init__(self, state, source_enabled, *, now_ms=None):
        self.state = state
        self.source_enabled = source_enabled
        self.now_ms = now_ms or (lambda: int(time.time() * 1000))
        self.launches = OrderedDict()
        self.first = OrderedDict()
        self.dex = OrderedDict()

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
        # A duplicate create may enrich canonical order metadata, but never
        # replace the original creator/source identity or claim completeness by inference.
        current = self.launches.get(mint)
        if current is None:
            self._put(self.launches, mint, dict(launch))
        elif current.get("creator") == creator:
            if (launch.get("orderVerified") is True
                    and current.get("orderVerified") is not True):
                current.update({
                    key: launch.get(key) for key in
                    ("slot", "transactionIndex", "eventIndex", "orderVerified", "coverageComplete")
                })
            elif (launch.get("orderVerified") is True
                  and launch.get("coverageComplete") is True
                  and current.get("orderVerified") is True):
                current["coverageComplete"] = True
        # Keep the launch subscription alive for other wallets' first buys.
        return True

    def add_dex(self, mint, source="dexscreener_active"):
        if not self.enabled:
            return True
        if not (self.state.get("dexLiveCaptureEnabled") is True
                and self.source_enabled(self.state, "dex_selection", source)
                and MINT_RE.fullmatch(str(mint or ""))):
            return False
        self._put(self.dex, mint, (self.now_ms() + DEX_WINDOW_MS, source))
        return True

    def _position(self, mint):
        # Never discard the last known position snapshot just because the DB is degraded.
        return mint in self.state.get("_shrineProtectedMints", ())

    def _dex_active(self, mint):
        deadline, source = self.dex.get(mint, (0, None))
        return (deadline >= self.now_ms() and self.state.get("dexLiveCaptureEnabled") is True
                and self.source_enabled(self.state, "dex_selection", source))

    def needs_subscription(self, mint):
        if not self.enabled:
            return True
        if self._position(mint) or self._dex_active(mint):
            return True
        launch = self.launches.get(mint)
        return bool(launch and self._source_on(launch)
                    and self.now_ms() - int(launch["eventAt"]) <= LAUNCH_MAX_AGE_MS)

    def raw_wanted(self, mint):
        return not self.enabled or self._position(mint) or self._dex_active(mint)

    def first_buy(self, event):
        """Claim first valid independent BUY before any amount/quality threshold."""
        if not self.enabled or not isinstance(event, dict):
            return None
        mint = str(event.get("mint") or "")
        launch = self.launches.get(mint)
        if not launch or not self._source_on(launch):
            return None
        if event.get("side") != "buy" or not MINT_RE.fullmatch(str(event.get("trader") or "")):
            return None
        if event["trader"] == launch["creator"] or not event.get("signature"):
            return None
        try:
            event_index = int(event.get("eventIndex", 0))
            if event_index < 0:
                return None
        except (TypeError, ValueError, OverflowError):
            return None
        # The claim is scoped to the buyer wallet, not globally to the mint.
        wallet_key = (mint, str(event["trader"]))
        event_key = (str(event["signature"]), event_index)
        existing = self.first.get(wallet_key)
        if existing is not None:
            existing_key, existing_event = existing
            if event_key == existing_key:
                # The same on-chain event may arrive from a second provider with
                # stronger order/coverage metadata; let the durable RPC enrich it.
                if (event.get("orderVerified") is True and
                        (existing_event.get("orderVerified") is not True
                         or (event.get("coverageComplete") is True
                             and existing_event.get("coverageComplete") is not True))):
                    pass
                else:
                    return None
            else:
                def order_key(value):
                    try:
                        if value.get("orderVerified") is not True:
                            return None
                        return (
                            int(value["slot"]), int(value["transactionIndex"]),
                            int(value.get("eventIndex", 0)),
                        )
                    except (KeyError, TypeError, ValueError, OverflowError):
                        return None
                old_order, new_order = order_key(existing_event), order_key(event)
                history_proven = (
                    event.get("historyVerified") is True
                    and event.get("coverageComplete") is True
                    and new_order is not None
                )
                if new_order is None:
                    return None
                if old_order is None:
                    if not history_proven:
                        return None
                elif new_order >= old_order:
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
        self._put(self.first, wallet_key, (event_key, dict(event)))
        return {"launch": dict(launch), "trade": dict(event)}

