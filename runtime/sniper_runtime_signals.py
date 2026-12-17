"""Small, process-local controls for the Sniper runtime (no trading side effects)."""
from __future__ import annotations

import asyncio

# Never poll faster than twice per second, even if the feeds are very busy.
# The existing one-second poll remains the recovery path when a signal is lost.
ENTRY_POLL_SECONDS = 1.0
ENTRY_MIN_WAIT_SECONDS = 0.5


def entry_signalling_request(supabase_request, signal, launch_enabled, state):
    """Wrap only feed requests; notify after a genuinely inserted BUY is committed."""
    async def request(method, path, **kwargs):
        result = await supabase_request(method, path, **kwargs)
        if (
            method == "POST"
            and path == "rpc/sniper_trade_upsert"
            and launch_enabled.is_set()
            and isinstance(result, dict)
            and result.get("side") == "buy"
            and result.get("signature")
            and not result.get("duplicate")
            and not result.get("ignored")
        ):
            # Event coalesces bursts. It does NOT choose candidates or submit orders.
            signal.set()
            state["liveEntrySignalCount"] = int(state.get("liveEntrySignalCount", 0)) + 1
        return result
    return request


async def wait_for_entry_poll(signal, *, min_wait=ENTRY_MIN_WAIT_SECONDS, interval=ENTRY_POLL_SECONDS):
    """Wait until the next bounded sweep; caller clears the event before the sweep."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + interval
    await asyncio.sleep(min_wait)
    if signal.is_set():
        return "trade"
    try:
        await asyncio.wait_for(signal.wait(), timeout=max(0.0, deadline - loop.time()))
        return "trade"
    except asyncio.TimeoutError:
        return "poll"


def select_trade_feed_provider(helius_ws_url, quicknode_ws_url, blocked_until, now):
    """Respect Helius cooldown; never silently retry a blocked provider."""
    if helius_ws_url and now >= blocked_until:
        return "helius"
    if quicknode_ws_url:
        return "quicknode"
    return None
