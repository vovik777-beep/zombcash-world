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
FLUSH_INTERVAL_SECONDS = 0.5
FLUSH_BATCH_SIZE = 100


def _positive_number(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def normalize_corto_trade(payload, received_at_ms=None):
    """Normalize documented Corto buy_sell_event_v1 fields for shadow comparison only."""
    if not isinstance(payload, dict):
        return None
    mint = str(payload.get("mint") or "").strip()
    signature = str(payload.get("signature") or "").strip()
    side = str(payload.get("txType") or payload.get("event") or "").strip().lower()
    pool = str(payload.get("pool") or "").strip().lower()
    if not MINT_RE.fullmatch(mint) or not signature or side not in {"buy", "sell"}:
        return None
    # Keep the shadow stream focused on Pump launchpad traffic. Corto's event
    # schema uses pump-fun/pump.swap family labels while filter names use pump.fun.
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
    # Reject obviously malformed timestamps but preserve stale timestamps in the
    # observation table: measuring provider delay is the purpose of this shadow feed.
    if event_at_ms <= 0 or event_at_ms > received + 300_000:
        return None
    return {
        "provider": "corto",
        "signature": signature[:128],
        "mint": mint,
        "side": side,
        "pool": pool[:48],
        "slot": int(payload.get("slot") or payload.get("block") or 0) or None,
        "event_at_ms": event_at_ms,
        "received_at_ms": received,
        "sol_amount": sol_amount,
        "token_amount": token_amount,
        "price_sol": price_sol,
        "trader": str(payload.get("txSigner") or "")[:64] or None,
        "source_mode": str(payload.get("source") or "")[:32] or None,
    }


async def corto_shadow_trade_worker(launch_enabled, supabase_request, state):
    """Observe Corto public stream alongside Shrine; never feeds live entry candidates."""
    backoff = 5
    while True:
        await launch_enabled.wait()
        batch = []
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
                    log.info("[Sniper] Corto public Data Stream connected in SHADOW mode")
                    backoff = 5
                    last_flush = time.monotonic()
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
                                            # Re-apply after handshake as well: some stream deployments
                                            # emit the greeting before processing the first client filter.
                                            await ws.send_json(CORTO_SUBSCRIBE)
                                            await ws.send_json({"type": "current_state"})
                                            log.info("[Sniper] Corto handshake received; shadow filter re-applied pools=%s events=%s",
                                                state["cortoAvailablePools"], state["cortoAvailableEvents"])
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
                                            mint = str(payload.get("mint") or "")
                                            if MINT_RE.fullmatch(mint):
                                                state["cortoCreatesSeen"] = int(state.get("cortoCreatesSeen", 0)) + 1
                                                state["cortoLastCreateAt"] = int(time.time() * 1000)
                                        elif kind in {"buy", "sell"}:
                                            received_ms = int(time.time() * 1000)
                                            normalized = normalize_corto_trade(payload, received_ms)
                                            if normalized:
                                                batch.append(normalized)
                                                state["cortoTradesSeen"] = int(state.get("cortoTradesSeen", 0)) + 1
                                                state["cortoLastTradeAt"] = received_ms
                                                state["cortoLastTradeMint"] = normalized["mint"]
                                                state["cortoLastProviderDelayMs"] = received_ms - normalized["event_at_ms"]
                                            else:
                                                state["cortoTradesIgnored"] = int(state.get("cortoTradesIgnored", 0)) + 1
                            elif message.type in {WSMsgType.CLOSED, WSMsgType.CLOSE, WSMsgType.ERROR}:
                                raise RuntimeError("corto_websocket_closed")
                        now = time.monotonic()
                        if batch and (len(batch) >= FLUSH_BATCH_SIZE or now - last_flush >= FLUSH_INTERVAL_SECONDS):
                            try:
                                result = await supabase_request(
                                    "POST", "rpc/sniper_feed_observations_upsert",
                                    payload={"p_events": batch[:FLUSH_BATCH_SIZE]},
                                )
                                persisted = int((result or {}).get("upserted") or 0) if isinstance(result, dict) else len(batch[:FLUSH_BATCH_SIZE])
                                state["cortoTradesPersisted"] = int(state.get("cortoTradesPersisted", 0)) + persisted
                                del batch[:FLUSH_BATCH_SIZE]
                                state["cortoLastPersistAt"] = int(time.time() * 1000)
                                state["cortoPersistErrors"] = 0
                            except Exception as exc:
                                state["cortoPersistErrors"] = int(state.get("cortoPersistErrors", 0)) + 1
                                state["cortoLastError"] = type(exc).__name__
                                log.warning("[Sniper] Corto shadow observation batch persist failed (%s)", type(exc).__name__)
                                # Bound memory under DB outages; never block the live engine.
                                if len(batch) > FLUSH_BATCH_SIZE * 5:
                                    del batch[:-FLUSH_BATCH_SIZE * 5]
                            last_flush = now
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            state.update({"cortoConnected": False, "cortoStatus": "reconnecting", "cortoLastError": type(exc).__name__})
            log.warning("[Sniper] Corto shadow stream disconnected (%s)", type(exc).__name__)
        finally:
            state["cortoConnected"] = False
        await asyncio.sleep(backoff)
        backoff = min(60, backoff * 2)
