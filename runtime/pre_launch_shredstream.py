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

from pre_launch_entry import (
    build_source_attribution, parse_pre_launch_create, confirmed_pump_create_curve,
    pump_curve_block_reason, pump_curve_execution_ready, pre_launch_enabled,
)
from sniper_execution import fetch_confirmed_transaction, _get_pump_curve_state

log = logging.getLogger("zombcash.sniper.pre_launch_shredstream")
QUEUE_MAXSIZE = 256
DEDUP_TTL_SECONDS = 900

def _event_name(event: Any) -> str:
    kind = getattr(event, "type", None)
    return str(getattr(kind, "value", kind) or "")


def _stream_thread(out: queue.Queue, stop: threading.Event, endpoint: str,
                   token: str, state: dict) -> None:
    """Blocking SDK stream isolated from asyncio; only CREATE events are queued."""
    started_ms = int(time.time() * 1000)
    state["preLaunchShredConnected"] = False
    state["preLaunchShredStatus"] = "connecting"
    state["preLaunchShredLastError"] = None
    state["preLaunchShredThreadStartedAt"] = started_ms
    try:
        from sol_parser import EventType, IncludeOnlyFilter, ShredStreamClient, ShredStreamConfig
        config = ShredStreamConfig.low_latency()
        config.auth_token = token
        client = ShredStreamClient.new_with_config(endpoint, config)
        wanted = IncludeOnlyFilter([EventType.PUMP_FUN_CREATE, EventType.PUMP_FUN_CREATE_V2])
        # SDK exposes a blocking iterator without a ready callback. Report
        # connected only after the iterator yields its first event.
        state["preLaunchShredStatus"] = "stream_started_waiting_first_event"
        for event in client.iter_dex_events(wanted):
            if stop.is_set():
                break
            now_ms = int(time.time() * 1000)
            if not state.get("preLaunchShredConnected"):
                state["preLaunchShredConnected"] = True
                state["preLaunchShredStatus"] = "connected"
                state["preLaunchShredConnectedAt"] = now_ms
                log.info("[Sniper] Pre-Launch ShredStream connected; receiving events")
            state["preLaunchShredLastEventAt"] = now_ms
            state["preLaunchShredEventsReceived"] = int(state.get("preLaunchShredEventsReceived", 0)) + 1
            create = parse_pre_launch_create(event)
            if create is None:
                continue
            try:
                out.put_nowait((create, now_ms))
            except queue.Full:
                state["preLaunchShredDropped"] = int(state.get("preLaunchShredDropped", 0)) + 1
                log.error("[Sniper] Pre-Launch ShredStream queue full; CREATE event dropped")
        state["preLaunchShredStatus"] = "stream_ended"
        log.warning("[Sniper] Pre-Launch ShredStream iterator ended")
    except Exception as exc:
        state["preLaunchShredStatus"] = "error"
        state["preLaunchShredLastError"] = type(exc).__name__
        log.warning("[Sniper] Pre-Launch ShredStream failed (%s)", type(exc).__name__)
    finally:
        state["preLaunchShredConnected"] = False
        state["preLaunchShredDisconnectedAt"] = int(time.time() * 1000)


async def pre_launch_confirmation_worker(supabase_request, state: dict,
                                           settings_loader=None, *, sleep=asyncio.sleep) -> None:
    """Confirm persisted CREATE signatures; never creates or submits BUY orders."""
    while True:
        try:
            settings = await settings_loader() if callable(settings_loader) else {}
            enabled = (
                isinstance(settings, dict)
                and isinstance(settings.get("pre_launch_entry"), dict)
                and settings["pre_launch_entry"].get("enabled") is True
            )
            if not enabled:
                state["preLaunchConfirmStatus"] = "disabled"
                await sleep(2)
                continue
            if not getattr(supabase_request, "db_available", lambda: True)():
                state["preLaunchConfirmStatus"] = "database_unavailable"
                await sleep(5)
                continue
            rows = await supabase_request(
                "POST", "rpc/sniper_pre_launch_create_pending",
                payload={"p_limit": 12},
            )
            if not isinstance(rows, list):
                raise RuntimeError("pre_launch_pending_rpc_invalid")
            confirmed = rejected = inconclusive = 0
            # Read the confirmed transaction directly. The confirmed commitment,
            # matching signature, slot and actual create instruction are the
            # authoritative proof; a separate status lookup is redundant.
            # Incomplete batches are retried in the next sweep, not in a long
            # per-candidate inner retry loop.
            async def verify(row):
                if not isinstance(row, dict):
                    return "inconclusive"
                mint = str(row.get("mint") or "")
                signature = str(row.get("creation_signature") or "")
                slot = row.get("creation_slot")
                if not mint or not signature or type(slot) is not int or slot <= 0:
                    return "inconclusive"
                try:
                    transaction = await fetch_confirmed_transaction(signature, attempts=1)
                    if not isinstance(transaction, dict) or transaction.get("slot") != slot:
                        return "inconclusive"
                    meta = transaction.get("meta")
                    if not isinstance(meta, dict) or "err" not in meta:
                        return "inconclusive"
                    reason = None
                    if meta["err"] is not None:
                        reason = "signature_status_chain_error"
                    else:
                        created_curve = confirmed_pump_create_curve(transaction, mint, signature)
                        if not created_curve:
                            reason = "confirmed_transaction_not_pump_create"
                        elif row.get("bonding_curve") and row["bonding_curve"] != created_curve:
                            reason = "confirmed_creation_curve_mismatch"
                        else:
                            curve_state = await _get_pump_curve_state(mint, force_refresh=True)
                            reason = pump_curve_block_reason(curve_state, created_curve)
                            # Definitively disallowed creates are retired once.
                            # Missing/bad RPC data remains inconclusive.
                            if reason not in (None, "mayhem_token_excluded",
                                              "pump_curve_already_completed",
                                              "pump_curve_non_sol_quote_unsupported"):
                                return "inconclusive"
                    current = await settings_loader() if callable(settings_loader) else {}
                    if not pre_launch_enabled(current):
                        return "inconclusive"
                    status = "rejected" if reason else "curve_ready"
                    result = await supabase_request(
                        "POST", "rpc/sniper_pre_launch_create_confirm",
                        payload={
                            "p_mint": mint, "p_creation_signature": signature,
                            "p_creation_slot": slot, "p_status": status,
                            "p_confirmation_slot": slot, "p_error": reason,
                        },
                    )
                    if not isinstance(result, dict) or result.get("ok") is not True:
                        return "inconclusive"
                    return "rejected" if reason else "confirmed"
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.warning("[Sniper] Pre-Launch candidate verification failed (%s)", type(exc).__name__)
                    return "inconclusive"

            # A small bounded cohort avoids serially waiting on 100 RPC chains,
            # but never launches an unbounded task per observed mint.
            for offset in range(0, len(rows), 2):
                outcomes = await asyncio.gather(*(verify(row) for row in rows[offset:offset + 2]))
                confirmed += outcomes.count("confirmed")
                rejected += outcomes.count("rejected")
                inconclusive += outcomes.count("inconclusive")

            state["preLaunchConfirmConfirmed"] = confirmed
            state["preLaunchConfirmRejected"] = rejected
            state["preLaunchConfirmInconclusive"] = inconclusive
            state["preLaunchConfirmLastAt"] = int(time.time() * 1000)
            state["preLaunchConfirmStatus"] = "ready"
            await sleep(1 if rows else 5)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            state["preLaunchConfirmStatus"] = "error"
            state["preLaunchConfirmLastError"] = type(exc).__name__
            log.warning("[Sniper] Pre-Launch confirmation worker failed (%s)", type(exc).__name__)
            await sleep(5)


async def pre_launch_shredstream_worker(settings_loader, state: dict,
                                        on_create=None) -> None:
    """Observe Shreds only while enabled; emit deduplicated create envelopes."""
    seen: dict[str, float] = {}
    thread = None
    stop = None
    events: queue.Queue = queue.Queue(maxsize=QUEUE_MAXSIZE)
    last_health_log = 0.0
    worker_started = False
    while True:
        try:
            settings = await settings_loader()
            if not worker_started:
                worker_started = True
                log.info("[Sniper] Pre-Launch ShredStream worker started")
            enabled = bool(
                isinstance(settings, dict)
                and isinstance(settings.get("pre_launch_entry"), dict)
                and settings["pre_launch_entry"].get("enabled") is True
            )
            if not enabled:
                state["preLaunchShredEnabled"] = False
                state["preLaunchShredStatus"] = "disabled"
                if time.monotonic() - last_health_log >= 30:
                    log.info("[Sniper] Pre-Launch ShredStream health enabled=false settings_status=%s",
                             state.get("discoverySourceSettingsStatus", "unknown"))
                    last_health_log = time.monotonic()
                while True:
                    try:
                        events.get_nowait()
                    except queue.Empty:
                        break
                seen.clear()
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
                missing = []
                if not endpoint:
                    missing.append("PUMP_SHREDSTREAM_ENDPOINT")
                if not token:
                    missing.append("PUMP_SHREDSTREAM_TOKEN")
                state["preLaunchShredConnected"] = False
                state["preLaunchShredStatus"] = "awaiting_free_feed_fallback"
                state["preLaunchShredMissingEnv"] = missing
                if state.get("_preLaunchShredMissingLogged") != tuple(missing):
                    log.info("[Sniper] Raw ShredStream credentials absent; using existing free CREATE feeds (PumpDev/PumpPortal)")
                    state["_preLaunchShredMissingLogged"] = tuple(missing)
                if time.monotonic() - last_health_log >= 30:
                    log.info("[Sniper] Pre-Launch health status=awaiting_free_feed_fallback missing_raw_shred_credentials=%s settings_status=%s",
                              ",".join(missing), state.get("discoverySourceSettingsStatus", "unknown"))
                    last_health_log = time.monotonic()
                await asyncio.sleep(10)
                continue

            state["preLaunchShredMissingEnv"] = []
            if thread is None or not thread.is_alive():
                stop = threading.Event()
                state["preLaunchShredReconnects"] = int(state.get("preLaunchShredReconnects", 0)) + 1
                state["preLaunchShredStatus"] = "connecting"
                log.info("[Sniper] Pre-Launch ShredStream connection attempt #%s", state["preLaunchShredReconnects"])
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
                if time.monotonic() - last_health_log >= 30:
                    alive = bool(thread is not None and thread.is_alive())
                    stream_status = state.get("preLaunchShredStatus", "unknown")
                    log.info("[Sniper] Pre-Launch ShredStream health enabled=true thread_alive=%s stream_status=%s events=%s creates=%s reconnects=%s",
                             alive, stream_status,
                             int(state.get("preLaunchShredEventsReceived", 0)),
                             int(state.get("preLaunchShredCreatesSeen", 0)),
                             int(state.get("preLaunchShredReconnects", 0)))
                    last_health_log = time.monotonic()
            if create is not None:
                now = time.monotonic()
                seen = {key: ts for key, ts in seen.items() if now - ts < DEDUP_TTL_SECONDS}
                key = f"{create.mint}:{create.signature}"
                if key in seen:
                    continue
                seen[key] = now
                while len(seen) > 4096:
                    seen.pop(next(iter(seen)))
                envelope = {
                    "create": create,
                    "received_at_ms": received_ms,
                    "source_attribution": build_source_attribution(
                        create, event_source="shredstream"
                    ),
                }
                state["preLaunchShredCreatesSeen"] = int(state.get("preLaunchShredCreatesSeen", 0)) + 1
                state["preLaunchShredLastCreateAt"] = received_ms
                state["preLaunchShredLastMint"] = create.mint
                log.info("[Sniper] Pre-Launch CREATE observed mint=%s slot=%s signature=%s",
                         create.mint, create.creation_slot, create.signature)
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
