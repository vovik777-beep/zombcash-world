from __future__ import annotations

import asyncio
import json
import logging
import math
import time

from aiohttp import ClientSession, ClientTimeout, WSMsgType

log = logging.getLogger("zombcash.sniper.corto")
CORTO_WS_URL = "wss://corto.fun/data-stream"
MINT_RE = __import__("re").compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
CORTO_SUBSCRIBE = {
    "type": "subscribe",
    "events": ["create", "buy", "sell", "migration"],
    "pools": ["pump.fun", "pump.swap"],
    "create": {"detail": "mid"},
}


def _positive_number(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def normalize_corto_trade(payload, received_at_ms=None):
    """Normalize Corto trades for transient metrics only; nothing is persisted."""
    if not isinstance(payload, dict):
        return None
    mint = str(payload.get("mint") or "").strip()
    signature = str(payload.get("signature") or "").strip()
    side = str(payload.get("txType") or payload.get("event") or "").strip().lower()
    pool = str(payload.get("pool") or "").strip().lower()
    if not MINT_RE.fullmatch(mint) or not signature or side not in {"buy", "sell"}:
        return None
    if pool not in {"pump-fun", "pump.fun", "pump.swap", "pump-amm", "pump-amm-v2"}:
        return None
    sol_amount = _positive_number(payload.get("solAmount"))
    token_amount = _positive_number(payload.get("tokenAmount"))
    price_sol = _positive_number(payload.get("price"))
    if price_sol is None and sol_amount and token_amount:
        price_sol = sol_amount / token_amount
    if price_sol is None:
        return None
    timestamp = _positive_number(payload.get("timestamp"))
    if timestamp is None:
        event_at_ms = int(received_at_ms or time.time() * 1000)
    else:
        event_at_ms = int(timestamp if timestamp >= 1_000_000_000_000 else timestamp * 1000)
    received = int(received_at_ms or time.time() * 1000)
    if event_at_ms <= 0 or event_at_ms > received + 300_000:
        return None
    return {
        "side": side,
        "event_at_ms": event_at_ms,
        "received_at_ms": received,
    }


async def corto_shadow_trade_worker(launch_enabled, state):
    """Observe Corto alongside Shrine using bounded in-memory counters only."""
    backoff = 5
    while True:
        await launch_enabled.wait()
        try:
            async with ClientSession(timeout=ClientTimeout(total=None)) as session:
                async with session.ws_connect(
                    CORTO_WS_URL, heartbeat=20, receive_timeout=5, max_msg_size=1_000_000
                ) as ws:
                    await ws.send_json(CORTO_SUBSCRIBE)
                    state.update({
                        "cortoEnabled": True,
                        "cortoConnected": True,
                        "cortoStatus": "connected_shadow",
                        "cortoLastError": None,
                        "cortoConnectedAt": int(time.time() * 1000),
                    })
                    log.info("[Sniper] Corto public Data Stream connected in SHADOW mode (memory metrics only)")
                    backoff = 5
                    last_summary = time.monotonic()
                    while launch_enabled.is_set() and not ws.closed:
                        try:
                            message = await ws.receive(timeout=1)
                        except asyncio.TimeoutError:
                            message = None
                        if message is not None:
                            if message.type == WSMsgType.TEXT:
                                try:
                                    payload = json.loads(message.data)
                                except (TypeError, ValueError):
                                    state["cortoMalformedMessages"] = int(state.get("cortoMalformedMessages", 0)) + 1
                                    payload = None
                                if isinstance(payload, dict):
                                    if payload.get("type") == "service":
                                        name = str(payload.get("name") or "")
                                        if name == "handshake":
                                            state["cortoHandshakeAt"] = int(time.time() * 1000)
                                            state["cortoAvailablePools"] = (payload.get("state") or {}).get("availablePools", [])
                                            state["cortoAvailableEvents"] = (payload.get("state") or {}).get("availableEvents", [])
                                            await ws.send_json(CORTO_SUBSCRIBE)
                                            await ws.send_json({"type": "current_state"})
                                            log.info("[Sniper] Corto handshake received; shadow filter re-applied")
                                        elif name == "subscription_ack":
                                            state["cortoSubscriptionAckAt"] = int(time.time() * 1000)
                                            log.info("[Sniper] Corto shadow subscription acknowledged")
                                        elif name == "error":
                                            error = payload.get("error") or {}
                                            state["cortoLastError"] = str(error.get("code") or error.get("message") or "stream_error")[:120]
                                            log.warning("[Sniper] Corto stream subscription error=%s", state["cortoLastError"])
                                    else:
                                        kind = str(payload.get("txType") or payload.get("event") or "").lower()
                                        if kind == "create":
                                            if MINT_RE.fullmatch(str(payload.get("mint") or "")):
                                                state["cortoCreatesSeen"] = int(state.get("cortoCreatesSeen", 0)) + 1
                                                state["cortoLastCreateAt"] = int(time.time() * 1000)
                                        elif kind in {"buy", "sell"}:
                                            received_ms = int(time.time() * 1000)
                                            normalized = normalize_corto_trade(payload, received_ms)
                                            if normalized:
                                                state["cortoTradesSeen"] = int(state.get("cortoTradesSeen", 0)) + 1
                                                key = "cortoBuysSeen" if kind == "buy" else "cortoSellsSeen"
                                                state[key] = int(state.get(key, 0)) + 1
                                                delay = max(0, received_ms - normalized["event_at_ms"])
                                                n = int(state.get("cortoTradesSeen", 0))
                                                old_avg = float(state.get("cortoAvgProviderDelayMs", 0) or 0)
                                                state["cortoAvgProviderDelayMs"] = round(old_avg + (delay - old_avg) / n, 2)
                                                state["cortoLastProviderDelayMs"] = delay
                                                state["cortoLastTradeAt"] = received_ms
                                            else:
                                                state["cortoTradesIgnored"] = int(state.get("cortoTradesIgnored", 0)) + 1
                            elif message.type in {WSMsgType.CLOSED, WSMsgType.CLOSE, WSMsgType.ERROR}:
                                raise RuntimeError("corto_websocket_closed")
                        now = time.monotonic()
                        if now - last_summary >= 60:
                            log.info(
                                "[Sniper] Corto shadow metrics trades=%s buys=%s sells=%s creates=%s avg_delay_ms=%s",
                                int(state.get("cortoTradesSeen", 0)),
                                int(state.get("cortoBuysSeen", 0)),
                                int(state.get("cortoSellsSeen", 0)),
                                int(state.get("cortoCreatesSeen", 0)),
                                state.get("cortoAvgProviderDelayMs"),
                            )
                            last_summary = now
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            state.update({"cortoConnected": False, "cortoStatus": "reconnecting", "cortoLastError": type(exc).__name__})
            log.warning("[Sniper] Corto shadow stream disconnected (%s)", type(exc).__name__)
        finally:
            state["cortoConnected"] = False
        await asyncio.sleep(backoff)
        backoff = min(60, backoff * 2)
