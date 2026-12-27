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

from pre_launch_entry import build_source_attribution, parse_pre_launch_create, pre_launch_event_is_fresh, pre_launch_supabase_request
from pre_launch_metrics import increment, observe_ms, set_gauge
from sniper_execution import fetch_confirmed_transaction, fetch_signature_status, _get_pump_curve_state

log = logging.getLogger("zombcash.sniper.pre_launch_shredstream")
QUEUE_MAXSIZE = 256
DEDUP_TTL_SECONDS = 900
DEDUP_MAXSIZE = 4096
RECONNECT_BASE_SECONDS = 1.0
RECONNECT_MAX_SECONDS = 30.0

def pump_curve_execution_ready(state: Any, expected_curve: str = "") -> bool:
    """Fail closed unless the confirmed mint has a live, incomplete Pump curve."""
    if not isinstance(state, dict):
        return False
    address = str(state.get("address") or "").strip()
    if expected_curve and address != str(expected_curve).strip():
        return False
    if state.get("complete") is not False:
        return False
    try:
        token_reserves = int(state.get("real_token_reserves", 0))
        quote_reserves = int(state.get("real_quote_reserves", 0))
        virtual_token = int(state.get("virtual_token_reserves", 0))
        virtual_quote = int(state.get("virtual_quote_reserves", 0))
    except (TypeError, ValueError):
        return False
    return min(token_reserves, quote_reserves, virtual_token, virtual_quote) > 0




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
            increment("shred_events_received")
            create = parse_pre_launch_create(event)
            if create is None:
                continue
            increment("shred_create_events")
            try:
                out.put_nowait((create, now_ms))
                increment("shred_create_enqueued")
                set_gauge("shred_queue_depth", out.qsize())
            except queue.Full:
                dropped = int(state.get("preLaunchShredDropped", 0)) + 1
                state["preLaunchShredDropped"] = dropped
                increment("shred_queue_overflow")
                set_gauge("shred_queue_depth", out.qsize())
                if dropped == 1 or dropped % 100 == 0:
                    log.warning("[Sniper] Pre-Launch ShredStream queue full; dropped=%s", dropped)
        state["preLaunchShredStatus"] = "stream_ended"
        log.warning("[Sniper] Pre-Launch ShredStream iterator ended")
    except Exception as exc:
        state["preLaunchShredStatus"] = "error"
        state["preLaunchShredLastError"] = type(exc).__name__
        log.warning("[Sniper] Pre-Launch ShredStream failed (%s)", type(exc).__name__)
    finally:
        state["preLaunchShredConnected"] = False
        state["preLaunchShredDisconnectedAt"] = int(time.time() * 1000)


def pump_curve_execution_ready(curve_state: Any, expected_curve: str = "") -> bool:
    """Technical Pump curve readiness only; deliberately no token-quality scoring."""
    if not isinstance(curve_state, dict):
        return False
    address = str(curve_state.get("address") or "")
    if not address or (expected_curve and address != expected_curve):
        return False
    if curve_state.get("complete") is not False:
        return False
    try:
        token_reserves = int(curve_state.get("real_token_reserves") or 0)
        # Match the canonical BUY executor: it requires real SOL quote reserves,
        # not merely virtual reserves used for curve pricing.
        quote_reserves = int(curve_state.get("real_quote_reserves") or 0)
    except (TypeError, ValueError, OverflowError):
        return False
    return token_reserves > 0 and quote_reserves > 0


async def pre_launch_confirmation_worker(supabase_request, state: dict,
                                           settings_loader=None, *, sleep=asyncio.sleep) -> None:
    """Confirm persisted CREATE signatures; never creates or submits BUY orders."""
    supabase_request = pre_launch_supabase_request(supabase_request)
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
            rows = await supabase_request(
                "POST", "rpc/sniper_pre_launch_create_pending_v2",
                payload={"p_limit": 20},
            )
            if not isinstance(rows, list):
                raise RuntimeError("pre_launch_pending_rpc_invalid")
            confirmed = rejected = inconclusive = 0
            set_gauge("confirmation_batch_size", len(rows))
            for row in rows:
                if not isinstance(row, dict):
                    continue
                mint = str(row.get("mint") or "")
                signature = str(row.get("creation_signature") or "")
                creation_slot = row.get("creation_slot")
                received_at_ms = row.get("received_at_ms")
                processing_started = time.monotonic()
                outcome = "inconclusive"
                increment("confirmations_started")
                set_gauge("confirmations_active", 1)
                try:
                    if not mint or not signature or not isinstance(creation_slot, int):
                        inconclusive += 1
                        continue
                    if not pre_launch_event_is_fresh(received_at_ms):
                        state["preLaunchConfirmStaleSkipped"] = int(state.get("preLaunchConfirmStaleSkipped", 0)) + 1
                        increment("confirmations_stale")
                        inconclusive += 1
                        continue
                    status = await fetch_signature_status(signature, pre_launch=True)
                    if not isinstance(status, dict):
                        inconclusive += 1
                        continue
                    if status.get("err") is not None:
                        result = await supabase_request(
                            "POST", "rpc/sniper_pre_launch_create_confirm",
                            payload={
                                "p_mint": mint, "p_creation_signature": signature,
                                "p_creation_slot": creation_slot, "p_status": "rejected",
                                "p_confirmation_slot": status.get("slot"),
                                "p_error": "signature_status_chain_error",
                            },
                        )
                        rejected_now = int(isinstance(result, dict) and result.get("ok") is True)
                        rejected += rejected_now
                        if rejected_now:
                            outcome = "rejected"
                        continue
                    if status.get("confirmationStatus") not in {"confirmed", "finalized"}:
                        inconclusive += 1
                        continue
                    if status.get("slot") != creation_slot:
                        # Slot mismatch can be a fork/replay or malformed provider event.
                        inconclusive += 1
                        continue
                    if not pre_launch_event_is_fresh(received_at_ms):
                        state["preLaunchConfirmStaleSkipped"] = int(state.get("preLaunchConfirmStaleSkipped", 0)) + 1
                        increment("confirmations_stale")
                        inconclusive += 1
                        continue
                    transaction = await fetch_confirmed_transaction(signature, attempts=2, pre_launch=True)
                    if not isinstance(transaction, dict) or transaction.get("slot") != creation_slot:
                        inconclusive += 1
                        continue
                    meta = transaction.get("meta")
                    message = (transaction.get("transaction") or {}).get("message") or {}
                    keys = message.get("accountKeys") or []
                    normalized = [
                        x if isinstance(x, str) else x.get("pubkey")
                        for x in keys if isinstance(x, (str, dict))
                    ]
                    loaded = (meta or {}).get("loadedAddresses") or {}
                    if isinstance(loaded, dict):
                        normalized.extend(
                            x for group in ("writable", "readonly")
                            for x in (loaded.get(group) or []) if isinstance(x, str)
                        )
                    if not isinstance(meta, dict) or meta.get("err") is not None or mint not in normalized:
                        result = await supabase_request(
                            "POST", "rpc/sniper_pre_launch_create_confirm",
                            payload={
                                "p_mint": mint, "p_creation_signature": signature,
                                "p_creation_slot": creation_slot, "p_status": "rejected",
                                "p_confirmation_slot": transaction.get("slot"),
                                "p_error": "confirmed_transaction_missing_mint_or_failed",
                            },
                        )
                        rejected_now = int(isinstance(result, dict) and result.get("ok") is True)
                        rejected += rejected_now
                        if rejected_now:
                            outcome = "rejected"
                        continue
                    if not pre_launch_event_is_fresh(received_at_ms):
                        state["preLaunchConfirmStaleSkipped"] = int(state.get("preLaunchConfirmStaleSkipped", 0)) + 1
                        increment("confirmations_stale")
                        inconclusive += 1
                        continue
                    curve_state = await _get_pump_curve_state(mint, force_refresh=True, pre_launch=True)
                    expected_curve = str(row.get("bonding_curve") or "")
                    if not pump_curve_execution_ready(curve_state, expected_curve):
                        inconclusive += 1
                        continue
                    if not pre_launch_event_is_fresh(received_at_ms):
                        state["preLaunchConfirmStaleSkipped"] = int(state.get("preLaunchConfirmStaleSkipped", 0)) + 1
                        increment("confirmations_stale")
                        inconclusive += 1
                        continue
                    result = await supabase_request(
                        "POST", "rpc/sniper_pre_launch_create_confirm",
                        payload={
                            "p_mint": mint, "p_creation_signature": signature,
                            "p_creation_slot": creation_slot, "p_status": "curve_ready",
                            "p_confirmation_slot": transaction.get("slot"),
                            "p_error": None,
                        },
                    )
                    confirmed_now = int(isinstance(result, dict) and result.get("ok") is True)
                    confirmed += confirmed_now
                    if confirmed_now:
                        outcome = "confirmed"
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    outcome = "failed"
                    inconclusive += 1
                    log.warning(
                        "[Sniper][PreLaunch] confirmation item failed mint=%s error=%s",
                        mint[:48], type(exc).__name__,
                    )
                finally:
                    increment(f"confirmations_{outcome}")
                    observe_ms("confirmation_processing", (time.monotonic() - processing_started) * 1000)
                    try:
                        observe_ms(
                            "confirmation_event_age",
                            max(0.0, time.time() * 1000 - float(received_at_ms)),
                        )
                    except (TypeError, ValueError, OverflowError):
                        pass
                    set_gauge("confirmations_active", 0)

            state["preLaunchConfirmConfirmed"] = confirmed
            state["preLaunchConfirmRejected"] = rejected
            state["preLaunchConfirmInconclusive"] = inconclusive
            state["preLaunchConfirmLastAt"] = int(time.time() * 1000)
            state["preLaunchConfirmStatus"] = "ready"
            await sleep(2 if rows else 5)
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
    reconnect_backoff_seconds = RECONNECT_BASE_SECONDS
    next_reconnect_at = 0.0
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
                reconnect_backoff_seconds = RECONNECT_BASE_SECONDS
                next_reconnect_at = 0.0
                state["preLaunchShredEnabled"] = False
                state["preLaunchShredStatus"] = "disabled"
                set_gauge("shred_active_subscriptions", 1 if thread is not None and thread.is_alive() else 0)
                set_gauge("shred_queue_depth", events.qsize())
                if time.monotonic() - last_health_log >= 30:
                    log.info("[Sniper] Pre-Launch ShredStream health enabled=false settings_status=%s",
                             state.get("discoverySourceSettingsStatus", "unknown"))
                    last_health_log = time.monotonic()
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
                intentional_stop = bool(stop is not None and stop.is_set())
                thread = None
                stop = None
                if intentional_stop:
                    reconnect_backoff_seconds = RECONNECT_BASE_SECONDS
                    next_reconnect_at = 0.0
                else:
                    next_reconnect_at = time.monotonic() + reconnect_backoff_seconds
                    reconnect_backoff_seconds = min(
                        RECONNECT_MAX_SECONDS, reconnect_backoff_seconds * 2
                    )
                    state["preLaunchShredReconnectBackoffSeconds"] = int(reconnect_backoff_seconds)
            endpoint = os.getenv("PUMP_SHREDSTREAM_ENDPOINT", "").strip()
            token = os.getenv("PUMP_SHREDSTREAM_TOKEN", "").strip()
            if not endpoint or not token:
                missing = []
                if not endpoint:
                    missing.append("PUMP_SHREDSTREAM_ENDPOINT")
                if not token:
                    missing.append("PUMP_SHREDSTREAM_TOKEN")
                state["preLaunchShredConnected"] = False
                set_gauge("shred_active_subscriptions", 1 if thread is not None and thread.is_alive() else 0)
                state["preLaunchShredStatus"] = "awaiting_free_feed_fallback"
                state["preLaunchShredMissingEnv"] = missing
                if state.get("_preLaunchShredMissingLogged") != tuple(missing):
                    log.info("[Sniper] Raw ShredStream credentials absent; using existing free CREATE feeds (PumpDev/PumpPortal)")
                    state["_preLaunchShredMissingLogged"] = tuple(missing)
                if time.monotonic() - last_health_log >= 30:
                    log.info("[Sniper] Pre-Launch health status=awaiting_free_feed_fallback missing_raw_shred_credentials=%s settings_status=%s",
                              ",".join(missing), state.get("discoverySourceSettingsStatus", "unknown"))
                    last_health_log = time.monotonic()
                reconnect_backoff_seconds = RECONNECT_BASE_SECONDS
                next_reconnect_at = 0.0
                await asyncio.sleep(10)
                continue

            state["preLaunchShredMissingEnv"] = []
            if thread is None and time.monotonic() >= next_reconnect_at:
                stop = threading.Event()
                state["preLaunchShredReconnects"] = int(state.get("preLaunchShredReconnects", 0)) + 1
                increment("shred_reconnect_attempts")
                state["preLaunchShredStatus"] = "connecting"
                log.info("[Sniper] Pre-Launch ShredStream connection attempt #%s", state["preLaunchShredReconnects"])
                thread = threading.Thread(
                    target=_stream_thread,
                    args=(events, stop, endpoint, token, state),
                    name="pre-launch-shredstream",
                    daemon=True,
                )
                thread.start()
            elif thread is None:
                state["preLaunchShredStatus"] = "reconnect_backoff"
                set_gauge("shred_reconnect_backoff_seconds", max(0.0, next_reconnect_at - time.monotonic()))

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
            if state.get("preLaunchShredConnected") is True:
                reconnect_backoff_seconds = RECONNECT_BASE_SECONDS
                next_reconnect_at = 0.0
                state["preLaunchShredReconnectBackoffSeconds"] = 0

            set_gauge("shred_active_subscriptions", 1 if thread is not None and thread.is_alive() else 0)
            set_gauge("shred_queue_depth", events.qsize())
            try:
                with events.mutex:
                    queued_items = list(events.queue)
                oldest_received = min((int(item[1]) for item in queued_items), default=0)
                set_gauge(
                    "shred_queue_oldest_age_ms",
                    max(0.0, time.time() * 1000 - oldest_received) if oldest_received else 0.0,
                )
            except Exception:
                pass

            if create is not None:
                observe_ms("shred_queue_age", max(0.0, time.time() * 1000 - float(received_ms)))
                now = time.monotonic()
                seen = {key: ts for key, ts in seen.items() if now - ts < DEDUP_TTL_SECONDS}
                key = f"{create.mint}:{create.signature}"
                if key in seen:
                    increment("shred_duplicates")
                    continue
                seen[key] = now
                increment("shred_unique_creates")
                while len(seen) > DEDUP_MAXSIZE:
                    seen.pop(next(iter(seen)), None)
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
                    try:
                        await on_create(envelope)
                        increment("shred_forwarded")
                    except Exception:
                        increment("shred_forward_errors")
                        raise
        except asyncio.CancelledError:
            if stop is not None:
                stop.set()
            raise
        except Exception as exc:
            state["preLaunchShredStatus"] = "reconnecting"
            state["preLaunchShredLastError"] = type(exc).__name__
            log.warning("[Sniper] Pre-Launch observer loop failed (%s)", type(exc).__name__)
            await asyncio.sleep(2)
