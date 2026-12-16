from __future__ import annotations

import asyncio
import logging
import os
import time

log = logging.getLogger("zombcash.sniper.publicnode")
PUBLICNODE_ENDPOINT = "solana-yellowstone-grpc.publicnode.com:443"
METRICS_LOG_INTERVAL_SECONDS = 60


def _event_name(event):
    kind = getattr(event, "type", None)
    return str(getattr(kind, "value", kind) or "")


def _event_metadata(event):
    data = getattr(event, "data", None)
    return getattr(data, "metadata", None) if data is not None else None


async def publicnode_yellowstone_shadow_worker(launch_enabled, state):
    """Observe PublicNode Yellowstone Pump.fun/PumpSwap events; never writes DB or trades."""
    backoff = 5
    while True:
        await launch_enabled.wait()
        token = os.getenv("PUBLICNODE_YELLOWSTONE_TOKEN", "").strip()
        if not token:
            state.update({
                "publicnodeEnabled": False,
                "publicnodeConnected": False,
                "publicnodeStatus": "awaiting_PUBLICNODE_YELLOWSTONE_TOKEN",
                "publicnodeLastError": None,
            })
            await asyncio.sleep(60)
            continue

        client = None
        try:
            from sol_parser import (
                ClientConfig,
                CommitmentLevel,
                EventType,
                OrderMode,
                Protocol,
                YellowstoneGrpc,
                event_type_filter_include_only,
                transaction_filter_for_protocols,
            )
            from sol_parser.clock import now_micros

            config = ClientConfig.default()
            config.enable_metrics = False
            config.connection_timeout_ms = 8_000
            config.request_timeout_ms = 15_000
            config.enable_tls = True
            config.max_retries = 2
            config.keep_alive_interval_ms = 15_000
            config.keep_alive_timeout_ms = 5_000
            config.buffer_size = 256
            config.max_concurrent_streams = 1
            config.order_mode = OrderMode.UNORDERED

            client = YellowstoneGrpc.new_with_config(PUBLICNODE_ENDPOINT, token, config)
            await client.connect()
            protocols = [Protocol.PUMP_FUN, Protocol.PUMP_SWAP]
            tx_filter = transaction_filter_for_protocols(protocols)
            tx_filter.vote = False
            tx_filter.failed = False
            wanted_events = [
                EventType.PUMP_FUN_BUY,
                EventType.PUMP_FUN_SELL,
                EventType.PUMP_FUN_BUY_EXACT_SOL_IN,
                EventType.PUMP_FUN_CREATE,
                EventType.PUMP_FUN_CREATE_V2,
                EventType.PUMP_FUN_MIGRATE,
                EventType.PUMP_SWAP_BUY,
                EventType.PUMP_SWAP_SELL,
                EventType.PUMP_SWAP_TRADE,
            ]
            queue = await client.subscribe_dex_events(
                [tx_filter], [], event_type_filter_include_only(wanted_events)
            )
            state.update({
                "publicnodeEnabled": True,
                "publicnodeConnected": True,
                "publicnodeStatus": "connected_shadow",
                "publicnodeLastError": None,
                "publicnodeConnectedAt": int(time.time() * 1000),
            })
            log.info("[Sniper] PublicNode Yellowstone connected in SHADOW mode (Pump.fun + PumpSwap; in-memory metrics only)")
            backoff = 5
            last_summary = time.monotonic()
            while launch_enabled.is_set():
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=1.0)
                except asyncio.TimeoutError:
                    event = None
                if event is not None:
                    name = _event_name(event)
                    data = getattr(event, "data", None)
                    metadata = _event_metadata(event)
                    now_us = now_micros()
                    recv_us = int(getattr(metadata, "grpc_recv_us", 0) or 0) if metadata else 0
                    latency_ms = max(0.0, (now_us - recv_us) / 1000.0) if recv_us else None
                    state["publicnodeEventsSeen"] = int(state.get("publicnodeEventsSeen", 0)) + 1
                    state["publicnodeLastEventAt"] = int(time.time() * 1000)
                    state["publicnodeLastEventType"] = name[:48]
                    state["publicnodeLastSlot"] = int(getattr(metadata, "slot", 0) or 0) or None if metadata else None
                    if latency_ms is not None:
                        state["publicnodeLastLatencyMs"] = round(latency_ms, 2)
                        state["publicnodeLatencySamples"] = int(state.get("publicnodeLatencySamples", 0)) + 1
                        old_avg = float(state.get("publicnodeAvgLatencyMs", 0.0) or 0.0)
                        n = int(state["publicnodeLatencySamples"])
                        state["publicnodeAvgLatencyMs"] = round(old_avg + (latency_ms - old_avg) / n, 2)
                    if name in {"PumpFunBuy", "PumpFunBuyExactSolIn", "PumpSwapBuy", "PumpSwapTrade"}:
                        is_buy = getattr(data, "is_buy", None)
                        if name != "PumpSwapTrade" or is_buy is True:
                            state["publicnodeBuysSeen"] = int(state.get("publicnodeBuysSeen", 0)) + 1
                        elif is_buy is False:
                            state["publicnodeSellsSeen"] = int(state.get("publicnodeSellsSeen", 0)) + 1
                    elif name in {"PumpFunSell", "PumpSwapSell"}:
                        state["publicnodeSellsSeen"] = int(state.get("publicnodeSellsSeen", 0)) + 1
                    elif name in {"PumpFunCreate", "PumpFunCreateV2"}:
                        state["publicnodeCreatesSeen"] = int(state.get("publicnodeCreatesSeen", 0)) + 1
                    elif name == "PumpFunMigrate":
                        state["publicnodeMigrationsSeen"] = int(state.get("publicnodeMigrationsSeen", 0)) + 1

                now = time.monotonic()
                if now - last_summary >= METRICS_LOG_INTERVAL_SECONDS:
                    log.info(
                        "[Sniper] PublicNode shadow metrics events=%s buys=%s sells=%s creates=%s avg_grpc_ms=%s last_slot=%s",
                        int(state.get("publicnodeEventsSeen", 0)),
                        int(state.get("publicnodeBuysSeen", 0)),
                        int(state.get("publicnodeSellsSeen", 0)),
                        int(state.get("publicnodeCreatesSeen", 0)),
                        state.get("publicnodeAvgLatencyMs"),
                        state.get("publicnodeLastSlot"),
                    )
                    last_summary = now
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            state.update({
                "publicnodeConnected": False,
                "publicnodeStatus": "reconnecting",
                "publicnodeLastError": type(exc).__name__,
            })
            log.warning("[Sniper] PublicNode Yellowstone shadow stream failed (%s)", type(exc).__name__)
        finally:
            state["publicnodeConnected"] = False
            if client is not None:
                try:
                    await client.disconnect()
                except Exception:
                    pass
        await asyncio.sleep(backoff)
        backoff = min(60, backoff * 2)
