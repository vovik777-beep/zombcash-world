"""Dedicated Pump.fun ShredStream observer for Pre-Launch Entry.

This module only observes/normalizes CREATE events. It never submits orders.
The consumer must re-check the persisted strategy switch and all execution
preconditions before handing a confirmed create to the existing Live lifecycle.
"""
from __future__ import annotations

import asyncio
import logging
import os
import queue
import threading
import time
from typing import Any

from pre_launch_entry import build_source_attribution, parse_pre_launch_create

log = logging.getLogger("zombcash.sniper.pre_launch_shredstream")
QUEUE_MAXSIZE = 256
DEDUP_TTL_SECONDS = 900


def _event_name(event: Any) -> str:
    kind = getattr(event, "type", None)
    return str(getattr(kind, "value", kind) or "")


def _stream_thread(out: queue.Queue, stop: threading.Event, endpoint: str,
                   token: str, state: dict) -> None:
    """Blocking SDK stream isolated from asyncio; only CREATE events are queued."""
    try:
        from sol_parser import EventType, IncludeOnlyFilter, ShredStreamClient, ShredStreamConfig
        config = ShredStreamConfig.low_latency()
        config.auth_token = token
        client = ShredStreamClient.new_with_config(endpoint, config)
        wanted = IncludeOnlyFilter([EventType.PUMP_FUN_CREATE, EventType.PUMP_FUN_CREATE_V2])
        state["preLaunchShredStatus"] = "connecting"
        for event in client.iter_dex_events(wanted):
            if stop.is_set():
                break
            create = parse_pre_launch_create(event)
            if create is None:
                continue
            try:
                out.put_nowait((create, int(time.time() * 1000)))
            except queue.Full:
                state["preLaunchShredDropped"] = int(state.get("preLaunchShredDropped", 0)) + 1
        state["preLaunchShredStatus"] = "stream_ended"
    except Exception as exc:
        state["preLaunchShredStatus"] = "error"
        state["preLaunchShredLastError"] = type(exc).__name__
        log.warning("[Sniper] Pre-Launch ShredStream failed (%s)", type(exc).__name__)
    finally:
        state["preLaunchShredConnected"] = False


async def pre_launch_shredstream_worker(settings_loader, state: dict,
                                        on_create=None) -> None:
    """Observe Shreds only while enabled; emit deduplicated create envelopes."""
    seen: dict[str, float] = {}
    thread = None
    stop = None
    events: queue.Queue = queue.Queue(maxsize=QUEUE_MAXSIZE)
    while True:
        try:
            settings = await settings_loader()
            enabled = bool(
                isinstance(settings, dict)
                and isinstance(settings.get("pre_launch_entry"), dict)
                and settings["pre_launch_entry"].get("enabled") is True
            )
            if not enabled:
                state["preLaunchShredEnabled"] = False
                state["preLaunchShredStatus"] = "disabled"
                if stop is not None:
                    stop.set()
                    if thread is not None and thread.is_alive():
                        state["preLaunchShredStatus"] = "stopping_stream"
                    else:
                        thread = None
                        stop = None
                await asyncio.sleep(1)
                continue

            state["preLaunchShredEnabled"] = True
            if thread is not None and not thread.is_alive():
                thread = None
                stop = None
            endpoint = os.getenv("PUMP_SHREDSTREAM_ENDPOINT", "").strip()
            token = os.getenv("PUMP_SHREDSTREAM_TOKEN", "").strip()
            if not endpoint or not token:
                state["preLaunchShredStatus"] = "awaiting_PUMP_SHREDSTREAM_ENDPOINT_AND_TOKEN"
                await asyncio.sleep(10)
                continue

            if thread is None or not thread.is_alive():
                stop = threading.Event()
                thread = threading.Thread(
                    target=_stream_thread,
                    args=(events, stop, endpoint, token, state),
                    name="pre-launch-shredstream",
                    daemon=True,
                )
                thread.start()

            try:
                create, received_ms = await asyncio.to_thread(events.get, True, 0.5)
            except queue.Empty:
                create = None
            if create is not None:
                now = time.monotonic()
                seen = {key: ts for key, ts in seen.items() if now - ts < DEDUP_TTL_SECONDS}
                key = f"{create.mint}:{create.signature}"
                if key in seen:
                    continue
                seen[key] = now
                envelope = {
                    "create": create,
                    "received_at_ms": received_ms,
                    "source_attribution": build_source_attribution(
                        create, event_source="shredstream"
                    ),
                }
                state["preLaunchShredCreatesSeen"] = int(state.get("preLaunchShredCreatesSeen", 0)) + 1
                state["preLaunchShredLastMint"] = create.mint
                if callable(on_create):
                    await on_create(envelope)
        except asyncio.CancelledError:
            if stop is not None:
                stop.set()
            raise
        except Exception as exc:
            state["preLaunchShredStatus"] = "reconnecting"
            state["preLaunchShredLastError"] = type(exc).__name__
            log.warning("[Sniper] Pre-Launch observer loop failed (%s)", type(exc).__name__)
            await asyncio.sleep(2)
