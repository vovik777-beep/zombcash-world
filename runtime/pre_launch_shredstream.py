"""Dedicated Pump.fun ShredStream observer for Pre-Launch Entry.

This module only observes/normalizes CREATE events. It never submits orders.
The consumer must re-check the persisted strategy switch and all execution
preconditions before handing a confirmed create to the existing Live lifecycle.
"""
from __future__ import annotations

import asyncio
import logging
import json
import base64
import os
import queue
import re
import threading
import time
from typing import Any

from pre_launch_entry import PreLaunchCreate, build_source_attribution, parse_pre_launch_create
from sniper_execution import fetch_confirmed_transaction, fetch_signature_status, _get_pump_curve_state, _solana_rpc_call

log = logging.getLogger("zombcash.sniper.pre_launch_shredstream")
QUEUE_MAXSIZE = 256
DEDUP_TTL_SECONDS = 900
PUMPDATA_CREATE_MAX_AGE_MS = 30_000
PUMPDATA_CREATE_HANDLER_QUEUE_MAXSIZE = 128
PUMPDATA_CREATE_HANDLER_WORKERS = 2

SHRINE_LAUNCHPAD_CREATE_PROGRAMS = {
    "PUMPFUN_MAYHEM": "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P",
    "BONK": "LanMV9sAd7wArD4vJFi2qDdfnVhFxYSUg6eADduJ3uj",
    "STONKFUN": "LanMV9sAd7wArD4vJFi2qDdfnVhFxYSUg6eADduJ3uj",
    "METEORA_DBC": "dbcij3LWUppWqq96dh6gJWwBifmcGfLSB5D4DuSMaqN",
}
SHRINE_SOL_QUOTE_MINTS = {
    "So11111111111111111111111111111111111111112",
    "11111111111111111111111111111111",
}

def _pre_launch_error_code(exc: Exception) -> str:
    """Expose only stable, non-sensitive failure categories in Pre-Launch logs."""
    message = str(exc).strip().lower()
    known = {
        "supabase request queue saturated": "supabase_request_queue_saturated",
        "supabase market storage pressure active": "supabase_market_storage_pressure",
        "supabase timeout backoff active": "supabase_timeout_backoff",
        "supabase transport failure": "supabase_transport_failure",
        "pre_launch_pending_rpc_invalid": "pre_launch_pending_rpc_invalid",
    }
    return known.get(message, type(exc).__name__)


async def _get_shrine_launchpad_pool_state(pool: str, protocol: str) -> dict | None:
    """Verify a non-Pump launch curve/pool exists under the exact expected on-chain program."""
    expected_owner = SHRINE_LAUNCHPAD_CREATE_PROGRAMS.get(str(protocol or "").upper())

    def inconclusive(reason: str, *, actual_owner: str = "", lamports: Any = None,
                     encoding: str = "", data_len: int | None = None) -> None:
        log.info(
            "[Sniper][PreLaunch] Shrine launchpad pool verification inconclusive "
            "protocol=%s pool=%s reason=%s expected_owner=%s actual_owner=%s "
            "lamports=%s encoding=%s data_len=%s",
            str(protocol or "").upper(), str(pool or "")[:48], reason,
            str(expected_owner or "")[:48], str(actual_owner or "")[:48],
            lamports, encoding, data_len,
        )

    if not expected_owner:
        inconclusive("unsupported_protocol")
        return None
    if not re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{32,44}", str(pool or "")):
        inconclusive("invalid_pool_address")
        return None
    try:
        response = await _solana_rpc_call(
            "getAccountInfo", [pool, {"encoding": "base64", "commitment": "confirmed"}],
        )
        value = response.get("value") if isinstance(response, dict) else None
        if value is None:
            inconclusive("pool_account_not_found")
            return None
        if not isinstance(value, dict):
            inconclusive("pool_account_response_invalid")
            return None
        actual_owner = str(value.get("owner") or "")
        lamports = value.get("lamports")
        if actual_owner != expected_owner:
            inconclusive("pool_owner_mismatch", actual_owner=actual_owner, lamports=lamports)
            return None
        if value.get("executable") is True:
            inconclusive("pool_account_executable", actual_owner=actual_owner, lamports=lamports)
            return None
        try:
            if int(lamports or 0) <= 0:
                inconclusive("pool_account_zero_lamports", actual_owner=actual_owner, lamports=lamports)
                return None
        except (TypeError, ValueError, OverflowError):
            inconclusive("pool_account_lamports_invalid", actual_owner=actual_owner, lamports=lamports)
            return None
        account_data = value.get("data")
        encoding = str(account_data[1]) if isinstance(account_data, list) and len(account_data) > 1 else ""
        if (not isinstance(account_data, list) or len(account_data) < 2
                or account_data[1] != "base64" or not isinstance(account_data[0], str)):
            inconclusive("pool_account_data_encoding_invalid", actual_owner=actual_owner,
                         lamports=lamports, encoding=encoding)
            return None
        try:
            raw = base64.b64decode(account_data[0], validate=True)
        except (ValueError, TypeError):
            inconclusive("pool_account_base64_invalid", actual_owner=actual_owner,
                         lamports=lamports, encoding=encoding)
            return None
        if len(raw) < 8:
            inconclusive("pool_account_data_too_short", actual_owner=actual_owner,
                         lamports=lamports, encoding=encoding, data_len=len(raw))
            return None
        log.info(
            "[Sniper][PreLaunch] Shrine launchpad pool verified protocol=%s pool=%s owner=%s data_len=%s",
            str(protocol or "").upper(), str(pool)[:48], actual_owner[:48], len(raw),
        )
        return {"address": pool, "owner": expected_owner, "data_len": len(raw)}
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        inconclusive("pool_rpc_" + type(exc).__name__)
        return None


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


def _pre_launch_curve_readiness_reason(curve_state: Any, expected_curve: str = "") -> str | None:
    """Return a diagnostic reason while preserving the canonical fail-closed curve checks."""
    if not isinstance(curve_state, dict):
        return "curve_account_unavailable"
    address = str(curve_state.get("address") or "")
    if not address:
        return "curve_address_missing"
    if expected_curve and address != expected_curve:
        return "curve_address_mismatch"
    if curve_state.get("complete") is not False:
        return "curve_not_open"
    try:
        token_reserves = int(curve_state.get("real_token_reserves") or 0)
        # Match the canonical BUY executor: it requires real SOL quote reserves,
        # not merely virtual reserves used for curve pricing.
        quote_reserves = int(curve_state.get("real_quote_reserves") or 0)
    except (TypeError, ValueError, OverflowError):
        return "curve_reserves_invalid"
    if token_reserves <= 0:
        return "curve_token_reserves_empty"
    if quote_reserves <= 0:
        return "curve_sol_reserves_empty"
    return None


def pump_curve_execution_ready(curve_state: Any, expected_curve: str = "") -> bool:
    """Technical Pump curve readiness only; deliberately no token-quality scoring."""
    return _pre_launch_curve_readiness_reason(curve_state, expected_curve) is None


async def _pre_launch_batch_statuses(rows, state):
    """Reuse confirmed evidence briefly; one batched status RPC for the rest."""
    statuses = {}
    missing = []
    cached = state.get("_preLaunchConfirmedStatuses", {})
    now = time.monotonic()
    for row in rows:
        if not isinstance(row, dict):
            continue
        signature = str(row.get("creation_signature") or "")
        if not re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{80,100}",signature) or signature in statuses or signature in missing:
            continue
        hit = cached.get(signature)
        if (hit and now-hit[0] <= 3.0 and isinstance(hit[1],dict)
                and hit[1].get("slot") == row.get("creation_slot")
                and hit[1].get("confirmationStatus") in {"confirmed","finalized"}
                and hit[1].get("err") is None):
            statuses[signature] = hit[1]
            state["preLaunchConfirmStatusReused"] = int(state.get("preLaunchConfirmStatusReused",0))+1
        else:
            missing.append(signature)
    if missing:
        try:
            result = await asyncio.wait_for(
                _solana_rpc_call("getSignatureStatuses",[missing,{"searchTransactionHistory":True}]),
                timeout=3.0)
            values = result.get("value") if isinstance(result,dict) else None
            if isinstance(values,list) and len(values)==len(missing):
                statuses.update(zip(missing,values))
            state["preLaunchConfirmStatusBatches"] = int(state.get("preLaunchConfirmStatusBatches",0))+1
        except asyncio.CancelledError:
            raise
        except Exception:
            state["preLaunchConfirmStatusBatchErrors"] = int(state.get("preLaunchConfirmStatusBatchErrors",0))+1
    return statuses

async def _pre_launch_confirm_evidence(row: dict, status: Any) -> dict:
    """Fetch and validate one CREATE concurrently; inconclusive paths are reason-coded."""
    def inconclusive(reason: str, **details) -> dict:
        return {"kind": "inconclusive", "reason": reason, **details}

    if not isinstance(row, dict):
        return inconclusive("create_row_invalid")
    mint = str(row.get("mint") or "")
    signature = str(row.get("creation_signature") or "")
    creation_slot = row.get("creation_slot")
    if not mint or not signature or not isinstance(creation_slot, int):
        return inconclusive("create_identity_invalid")
    if not isinstance(status, dict):
        return inconclusive("signature_status_unavailable")
    if status.get("err") is not None:
        return {
            "kind": "rejected", "mint": mint, "signature": signature,
            "creation_slot": creation_slot,
            "confirmation_slot": status.get("slot"),
            "error": "signature_status_chain_error",
        }
    if status.get("confirmationStatus") not in {"confirmed", "finalized"}:
        return inconclusive(
            "signature_not_confirmed",
            confirmation_status=status.get("confirmationStatus"),
        )
    if status.get("slot") != creation_slot:
        return inconclusive(
            "signature_slot_mismatch",
            confirmation_slot=status.get("slot"),
        )
    transaction_started = time.monotonic()
    try:
        transaction = await asyncio.wait_for(
            fetch_confirmed_transaction(signature, attempts=2), timeout=2.5,
        )
    except asyncio.TimeoutError:
        return inconclusive(
            "transaction_lookup_timeout",
            stage_ms={"transaction": round((time.monotonic()-transaction_started)*1000.0,1)},
        )
    transaction_ms = round((time.monotonic()-transaction_started)*1000.0,1)
    if not isinstance(transaction, dict):
        return inconclusive(
            "transaction_unavailable",
            stage_ms={"transaction": transaction_ms},
        )
    if transaction.get("slot") != creation_slot:
        return inconclusive(
            "transaction_slot_mismatch",
            transaction_slot=transaction.get("slot"),
            stage_ms={"transaction": transaction_ms},
        )
    meta = transaction.get("meta")
    message = (transaction.get("transaction") or {}).get("message") or {}
    keys = message.get("accountKeys") or []
    normalized = [
        item if isinstance(item, str) else item.get("pubkey")
        for item in keys if isinstance(item, (str, dict))
    ]
    loaded = (meta or {}).get("loadedAddresses") or {}
    if isinstance(loaded, dict):
        normalized.extend(
            item for group in ("writable", "readonly")
            for item in (loaded.get(group) or []) if isinstance(item, str)
        )
    if not isinstance(meta, dict) or meta.get("err") is not None or mint not in normalized:
        return {
            "kind": "rejected", "mint": mint, "signature": signature,
            "creation_slot": creation_slot,
            "confirmation_slot": transaction.get("slot"),
            "error": "confirmed_transaction_missing_mint_or_failed",
        }
    attribution = row.get("attribution") if isinstance(row.get("attribution"), dict) else {}
    launch_protocol = str(attribution.get("launch_protocol") or "").upper()
    if launch_protocol in SHRINE_LAUNCHPAD_CREATE_PROGRAMS:
        expected_pool = str(row.get("bonding_curve") or "")
        expected_program = SHRINE_LAUNCHPAD_CREATE_PROGRAMS[launch_protocol]
        if expected_program not in normalized:
            return {
                "kind": "rejected", "mint": mint, "signature": signature,
                "creation_slot": creation_slot, "confirmation_slot": transaction.get("slot"),
                "error": "confirmed_transaction_missing_launchpad_program",
            }
        if not expected_pool or expected_pool not in normalized:
            return {
                "kind": "rejected", "mint": mint, "signature": signature,
                "creation_slot": creation_slot, "confirmation_slot": transaction.get("slot"),
                "error": "confirmed_transaction_missing_launchpad_pool",
            }
        quote_mint = str(attribution.get("quote_mint") or "")
        if quote_mint not in SHRINE_SOL_QUOTE_MINTS:
            return {
                "kind": "rejected", "mint": mint, "signature": signature,
                "creation_slot": creation_slot, "confirmation_slot": transaction.get("slot"),
                "error": "launchpad_non_sol_quote_unsupported",
            }
        curve_started = time.monotonic()
        try:
            pool_state = await asyncio.wait_for(
                _get_shrine_launchpad_pool_state(expected_pool, launch_protocol), timeout=2.0,
            )
        except asyncio.TimeoutError:
            pool_state = None
        curve_ms = round((time.monotonic()-curve_started)*1000.0,1)
        if not isinstance(pool_state, dict):
            return inconclusive(
                "launchpad_pool_state_unverified",
                stage_ms={"transaction": transaction_ms, "curve": curve_ms},
            )
        return {
            "kind": "curve_ready", "mint": mint, "signature": signature,
            "creation_slot": creation_slot, "confirmation_slot": transaction.get("slot"),
            "launch_protocol": launch_protocol, "stage_ms": {"transaction": transaction_ms, "curve": curve_ms},
        }
    if launch_protocol and launch_protocol not in {"PUMPFUN", "PUMPFUN_MAYHEM"}:
        return {
            "kind": "rejected", "mint": mint, "signature": signature,
            "creation_slot": creation_slot, "confirmation_slot": transaction.get("slot"),
            "error": "unsupported_launch_protocol",
        }
    curve_started = time.monotonic()
    try:
        curve_state = await asyncio.wait_for(
            _get_pump_curve_state(mint, force_refresh=True), timeout=2.0,
        )
    except asyncio.TimeoutError:
        return inconclusive(
            "curve_lookup_timeout",
            stage_ms={
                "transaction": transaction_ms,
                "curve": round((time.monotonic()-curve_started)*1000.0,1),
            },
        )
    curve_ms = round((time.monotonic()-curve_started)*1000.0,1)
    expected_curve = str(row.get("bonding_curve") or "")
    curve_reason = _pre_launch_curve_readiness_reason(curve_state, expected_curve)
    if curve_reason:
        return inconclusive(
            curve_reason,
            stage_ms={"transaction": transaction_ms, "curve": curve_ms},
        )
    return {
        "kind": "curve_ready", "mint": mint, "signature": signature,
        "creation_slot": creation_slot,
        "confirmation_slot": transaction.get("slot"),
        "mayhem_mode": curve_state.get("is_mayhem_mode"),
        "stage_ms": {"transaction": transaction_ms, "curve": curve_ms},
    }


async def _defer_pre_launch_confirmation_batch(supabase_request, items: list[dict]) -> int:
    """Back off inconclusive CREATEs without refreshing their 30-second lifetime."""
    if not items:
        return 0
    from supabase_priority import priority_context
    async with priority_context("buy_top"):
        result = await supabase_request(
            "POST", "rpc/sniper_pre_launch_create_defer_batch",
            payload={"p_items": items, "p_retry_seconds": 1.5},
        )
    if isinstance(result, int) and not isinstance(result, bool):
        return max(0, result)
    if isinstance(result, dict):
        value = result.get("deferred_count", result.get("count", 0))
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            return 0
    return 0


async def pre_launch_confirmation_worker(supabase_request, state: dict,
                                           settings_loader=None, *, sleep=asyncio.sleep, admission=None) -> None:
    """Confirm persisted CREATE signatures concurrently; never creates or submits BUY orders.

    The pending RPC is bounded to eight newest events. Chain evidence is fetched
    concurrently so one slow signature/curve lookup cannot consume the entire
    freshness window for every other event in the batch. The database's 30-second
    received_at check remains the final authority when promoting an event.
    """
    from supabase_priority import priority_context

    while True:
        try:
            async with priority_context("buy_top"):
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
            admitted = True
            if callable(admission):
                async with priority_context("buy_top"):
                    admitted = await admission()
            if (not getattr(supabase_request, "db_available", lambda: True)()
                    or not getattr(supabase_request, "market_storage_available", lambda: True)()
                    or not admitted):
                state["preLaunchConfirmStatus"] = "capacity_or_storage_wait"
                await sleep(2)
                continue
            confirm_cycle_started = time.monotonic()
            pending_query_started = time.monotonic()
            async with priority_context("buy_top"):
                rows = await supabase_request(
                    "POST", "rpc/sniper_pre_launch_create_pending_with_attribution",
                    payload={"p_limit": 8},
                )
            pending_query_ms = round((time.monotonic() - pending_query_started) * 1000.0, 1)
            state["preLaunchConfirmPendingQueryLastMs"] = pending_query_ms
            if not isinstance(rows, list):
                raise RuntimeError("pre_launch_pending_rpc_invalid")
            rows = rows[:8]
            confirmed = rejected = inconclusive = 0
            status_started = time.monotonic()
            statuses = await _pre_launch_batch_statuses(rows, state)
            status_ms = round((time.monotonic() - status_started) * 1000.0, 1)

            # A bounded batch of at most eight rows is validated in parallel.
            # Per-call timeouts remain strict; no event receives a refreshed
            # timestamp and no stale event can pass the SQL confirmation gate.
            evidence_started = time.monotonic()
            evidence = await asyncio.gather(
                *(
                    _pre_launch_confirm_evidence(
                        row,
                        statuses.get(str(row.get("creation_signature") or ""))
                        if isinstance(row, dict) else None,
                    )
                    for row in rows
                ),
                return_exceptions=True,
            )
            evidence_ms = round((time.monotonic() - evidence_started) * 1000.0, 1)
            state["preLaunchConfirmEvidenceLastMs"] = evidence_ms

            # Re-read the switch once after chain work and before any state writes.
            current = await settings_loader() if callable(settings_loader) else {}
            current_branch = current.get("pre_launch_entry") if isinstance(current, dict) else None
            if not isinstance(current_branch, dict) or current_branch.get("enabled") is not True:
                state["preLaunchConfirmStatus"] = "disabled"
                await sleep(0.5)
                continue

            inconclusive_reasons = {}
            deferred_rows = []
            for row, item in zip(rows, evidence):
                mint_label = str(row.get("mint") or "")[:48] if isinstance(row, dict) else "unknown"
                if isinstance(item, BaseException):
                    inconclusive += 1
                    reason = "evidence_exception_" + type(item).__name__
                    inconclusive_reasons[reason] = inconclusive_reasons.get(reason, 0) + 1
                    if isinstance(row, dict):
                        deferred_rows.append({
                            "mint": str(row.get("mint") or ""),
                            "creation_signature": str(row.get("creation_signature") or ""),
                            "creation_slot": row.get("creation_slot"),
                            "reason": reason,
                        })
                    log.warning(
                        "[Sniper][PreLaunch] confirmation inconclusive mint=%s reason=%s",
                        mint_label, reason,
                    )
                    continue
                if not isinstance(item, dict):
                    inconclusive += 1
                    reason = "evidence_result_invalid"
                    inconclusive_reasons[reason] = inconclusive_reasons.get(reason, 0) + 1
                    if isinstance(row, dict):
                        deferred_rows.append({
                            "mint": str(row.get("mint") or ""),
                            "creation_signature": str(row.get("creation_signature") or ""),
                            "creation_slot": row.get("creation_slot"),
                            "reason": reason,
                        })
                    continue
                if item.get("kind") == "inconclusive":
                    inconclusive += 1
                    reason = str(item.get("reason") or "inconclusive_unspecified")
                    inconclusive_reasons[reason] = inconclusive_reasons.get(reason, 0) + 1
                    if isinstance(row, dict):
                        deferred_rows.append({
                            "mint": str(row.get("mint") or ""),
                            "creation_signature": str(row.get("creation_signature") or ""),
                            "creation_slot": row.get("creation_slot"),
                            "reason": reason,
                        })
                    log.info(
                        "[Sniper][PreLaunch] confirmation inconclusive mint=%s reason=%s stage_ms=%s",
                        mint_label, reason, item.get("stage_ms") or {},
                    )
                    continue
                mint = str(item.get("mint") or "")
                signature = str(item.get("signature") or "")
                creation_slot = item.get("creation_slot")
                confirmation_slot = item.get("confirmation_slot")
                if item.get("kind") == "rejected":
                    write_started = time.monotonic()
                    async with priority_context("buy_top"):
                        result = await supabase_request(
                            "POST", "rpc/sniper_pre_launch_create_confirm",
                            payload={
                                "p_mint": mint, "p_creation_signature": signature,
                                "p_creation_slot": creation_slot, "p_status": "rejected",
                                "p_confirmation_slot": confirmation_slot,
                                "p_error": item.get("error"),
                            },
                        )
                    write_ms = round((time.monotonic() - write_started) * 1000.0, 1)
                    state["preLaunchConfirmWriteLastMs"] = write_ms
                    log.info(
                        "[Sniper][PreLaunch] confirmation write outcome=rejected mint=%s rpc_ms=%.1f",
                        mint[:48], write_ms,
                    )
                    rejected += int(isinstance(result, dict) and result.get("ok") is True)
                    continue
                if item.get("kind") != "curve_ready":
                    inconclusive += 1
                    reason = "evidence_kind_invalid"
                    inconclusive_reasons[reason] = inconclusive_reasons.get(reason, 0) + 1
                    deferred_rows.append({
                        "mint": str(row.get("mint") or ""),
                        "creation_signature": str(row.get("creation_signature") or ""),
                        "creation_slot": row.get("creation_slot"),
                        "reason": reason,
                    })
                    continue
                mayhem_mode = item.get("mayhem_mode")
                write_started = time.monotonic()
                async with priority_context("buy_top"):
                    result = await supabase_request(
                        "POST", "rpc/sniper_pre_launch_create_confirm",
                        payload={
                            "p_mint": mint, "p_creation_signature": signature,
                            "p_creation_slot": creation_slot, "p_status": "curve_ready",
                            "p_confirmation_slot": confirmation_slot,
                            "p_error": None,
                        },
                    )
                write_ms = round((time.monotonic() - write_started) * 1000.0, 1)
                state["preLaunchConfirmWriteLastMs"] = write_ms
                log.info(
                    "[Sniper][PreLaunch] confirmation write outcome=curve_ready mint=%s rpc_ms=%.1f",
                    mint[:48], write_ms,
                )
                if isinstance(result, dict) and result.get("ok") is True:
                    if isinstance(mayhem_mode, bool):
                        flags = state.setdefault("_preLaunchVerifiedMayhem", {})
                        flags[mint] = (time.monotonic(), mayhem_mode)
                        while len(flags) > 256:
                            flags.pop(next(iter(flags)))
                    confirmed += 1
                    wake = state.get("_preLaunchReadyWakeEvent")
                    if isinstance(wake, asyncio.Event):
                        wake.set()

            if deferred_rows:
                try:
                    deferred_count = await _defer_pre_launch_confirmation_batch(
                        supabase_request, deferred_rows,
                    )
                    state["preLaunchConfirmDeferredLastBatch"] = deferred_count
                except asyncio.CancelledError:
                    raise
                except Exception as defer_exc:
                    state["preLaunchConfirmDeferErrors"] = int(
                        state.get("preLaunchConfirmDeferErrors", 0)
                    ) + 1
                    log.warning(
                        "[Sniper][PreLaunch] confirmation defer failed error_type=%s rows=%s",
                        type(defer_exc).__name__, len(deferred_rows),
                    )

            confirm_cycle_ms = round((time.monotonic() - confirm_cycle_started) * 1000.0, 1)
            state["preLaunchConfirmCycleLastMs"] = confirm_cycle_ms
            state["preLaunchConfirmCycleCount"] = int(state.get("preLaunchConfirmCycleCount", 0)) + 1
            if rows:
                log.info(
                    "[Sniper][PreLaunch] confirmation batch rows=%s confirmed=%s rejected=%s inconclusive=%s "
                    "inconclusive_reasons=%s pending_rpc_ms=%.1f status_ms=%.1f chain_evidence_ms=%.1f total_ms=%.1f",
                    len(rows), confirmed, rejected, inconclusive, inconclusive_reasons,
                    pending_query_ms, status_ms, evidence_ms, confirm_cycle_ms,
                )
                state["preLaunchConfirmInconclusiveReasonsLastBatch"] = dict(inconclusive_reasons)
            state["preLaunchConfirmConfirmed"] = confirmed
            state["preLaunchConfirmRejected"] = rejected
            state["preLaunchConfirmInconclusive"] = inconclusive
            state["preLaunchConfirmLastAt"] = int(time.time() * 1000)
            state["preLaunchConfirmStatus"] = "ready"
            if rows:
                await sleep(0.25)
            else:
                wake = state.get("_preLaunchConfirmWakeEvent")
                await sleep(0.25)
                if isinstance(wake, asyncio.Event):
                    try:
                        await asyncio.wait_for(wake.wait(), timeout=1.5)
                    except asyncio.TimeoutError:
                        pass
                    wake.clear()
                else:
                    await sleep(1.5)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            state["preLaunchConfirmStatus"] = "error"
            error_code = _pre_launch_error_code(exc)
            state["preLaunchConfirmLastError"] = error_code
            log.warning("[Sniper] Pre-Launch confirmation worker failed error_code=%s", error_code)
            await sleep(5)


async def _pumpdata_create_feed(on_create, state: dict, seen: dict[str, float]) -> None:
    """Free PumpData processed CREATE feed; chain confirmation remains mandatory."""
    import aiohttp

    key = os.getenv("PUMPDATA_API_KEY", "").strip()
    url = "wss://pumpdata.fun/stream?types=create&commitment=processed&sigs=1"
    if key:
        url += "&key=" + key
    state["preLaunchShredProvider"] = "pumpdata"
    state["preLaunchShredStatus"] = "connecting"
    timeout = aiohttp.ClientTimeout(total=None, connect=10, sock_read=35)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.ws_connect(url, heartbeat=20, receive_timeout=35, max_msg_size=256 * 1024) as ws:
            state["preLaunchShredConnected"] = True
            state["preLaunchShredStatus"] = "connected"
            state["preLaunchShredConnectedAt"] = int(time.time() * 1000)
            log.info("[Sniper] PumpData CREATE feed connected commitment=processed key_configured=%s", bool(key))
            async for message in ws:
                if message.type == aiohttp.WSMsgType.TEXT:
                    try:
                        event = json.loads(message.data)
                    except (TypeError, ValueError):
                        state["preLaunchPumpDataMalformed"] = int(state.get("preLaunchPumpDataMalformed", 0)) + 1
                        continue
                    if not isinstance(event, dict):
                        continue
                    kind = str(event.get("type") or "").lower()
                    if kind == "ping":
                        state["preLaunchPumpDataLastPingAt"] = int(time.time() * 1000)
                        continue
                    if kind == "hello":
                        state["preLaunchPumpDataHello"] = True
                        continue
                    if kind == "revert":
                        # The persisted confirmation worker checks signature status and rejects
                        # failed/reverted transactions before a candidate can become BUY-ready.
                        state["preLaunchPumpDataReverts"] = int(state.get("preLaunchPumpDataReverts", 0)) + len(event.get("sigs") or [])
                        log.info("[Sniper] PumpData processed feed revert observed signatures=%s reason=%s",
                                 len(event.get("sigs") or []), str(event.get("reason") or "unknown"))
                        continue
                    if kind != "create":
                        continue
                    mint = str(event.get("mint") or "").strip()
                    signature = str(event.get("signature") or "").strip()
                    slot = event.get("slot")
                    if not mint or not signature or not isinstance(slot, int) or isinstance(slot, bool) or slot <= 0:
                        state["preLaunchPumpDataInvalidCreates"] = int(state.get("preLaunchPumpDataInvalidCreates", 0)) + 1
                        continue
                    received_ms = int(event.get("seen_ms") or time.time() * 1000)
                    age_ms = max(0, int(time.time() * 1000) - received_ms)
                    if age_ms >= PUMPDATA_CREATE_MAX_AGE_MS:
                        state["preLaunchShredStaleDrops"] = int(state.get("preLaunchShredStaleDrops", 0)) + 1
                        continue
                    now = time.monotonic()
                    for old_key, old_at in list(seen.items()):
                        if now - old_at >= DEDUP_TTL_SECONDS:
                            seen.pop(old_key, None)
                    dedup_key = f"{mint}:{signature}"
                    if dedup_key in seen:
                        continue
                    seen[dedup_key] = now
                    create = PreLaunchCreate(
                        mint=mint, signature=signature, creation_slot=slot,
                        bonding_curve="", creator=str(event.get("deployer") or ""),
                    )
                    envelope = {
                        "create": create,
                        "received_at_ms": received_ms,
                        "source_attribution": build_source_attribution(create, event_source="pumpdata"),
                    }
                    state["preLaunchShredEventsReceived"] = int(state.get("preLaunchShredEventsReceived", 0)) + 1
                    state["preLaunchShredCreatesSeen"] = int(state.get("preLaunchShredCreatesSeen", 0)) + 1
                    state["preLaunchShredLastEventAt"] = received_ms
                    state["preLaunchShredLastCreateAt"] = received_ms
                    state["preLaunchShredLastMint"] = mint
                    state["preLaunchPumpDataLastSlot"] = max(int(state.get("preLaunchPumpDataLastSlot", 0)), slot)
                    if callable(on_create):
                        accepted = await on_create(envelope)
                        if accepted is False:
                            seen.pop(dedup_key, None)
                elif message.type in {aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR}:
                    raise RuntimeError("pumpdata_websocket_closed")
    raise RuntimeError("pumpdata_websocket_ended")


async def pre_launch_shredstream_worker(settings_loader, state: dict,
                                        on_create=None) -> None:
    """Observe PumpData CREATEs and hand them to a bounded, concurrent persistence queue."""
    seen: dict[str, float] = {}
    thread = None
    stop = None
    events: queue.Queue = queue.Queue(maxsize=QUEUE_MAXSIZE)
    last_health_log = 0.0
    worker_started = False
    handler_queue: asyncio.Queue = asyncio.Queue(maxsize=PUMPDATA_CREATE_HANDLER_QUEUE_MAXSIZE)
    handler_tasks = []

    async def _handle_create_queue() -> None:
        while True:
            envelope = await handler_queue.get()
            try:
                settings = await settings_loader()
                branch = settings.get("pre_launch_entry") if isinstance(settings, dict) else None
                if not isinstance(branch, dict) or branch.get("enabled") is not True:
                    state["preLaunchPumpDataHandlerDisabledDrops"] = int(
                        state.get("preLaunchPumpDataHandlerDisabledDrops", 0)
                    ) + 1
                    continue
                received_ms = envelope.get("received_at_ms") if isinstance(envelope, dict) else None
                if (not isinstance(received_ms, (int, float))
                        or int(time.time() * 1000) - int(received_ms) >= PUMPDATA_CREATE_MAX_AGE_MS):
                    state["preLaunchPumpDataHandlerStaleDrops"] = int(
                        state.get("preLaunchPumpDataHandlerStaleDrops", 0)
                    ) + 1
                    continue
                await on_create(envelope)
                state["preLaunchPumpDataHandlerProcessed"] = int(
                    state.get("preLaunchPumpDataHandlerProcessed", 0)
                ) + 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                state["preLaunchPumpDataHandlerErrors"] = int(
                    state.get("preLaunchPumpDataHandlerErrors", 0)
                ) + 1
                log.warning(
                    "[Sniper][PreLaunch] PumpData CREATE handler failed error_code=%s",
                    _pre_launch_error_code(exc),
                )
            finally:
                handler_queue.task_done()
                state["preLaunchPumpDataHandlerQueueDepth"] = handler_queue.qsize()

    async def _enqueue_create(envelope) -> bool:
        received_ms = envelope.get("received_at_ms") if isinstance(envelope, dict) else None
        if (not isinstance(received_ms, (int, float))
                or int(time.time() * 1000) - int(received_ms) >= PUMPDATA_CREATE_MAX_AGE_MS):
            state["preLaunchPumpDataHandlerStaleDrops"] = int(
                state.get("preLaunchPumpDataHandlerStaleDrops", 0)
            ) + 1
            return False
        try:
            handler_queue.put_nowait(envelope)
        except asyncio.QueueFull:
            state["preLaunchPumpDataHandlerQueueDrops"] = int(
                state.get("preLaunchPumpDataHandlerQueueDrops", 0)
            ) + 1
            state["preLaunchPumpDataHandlerQueueDepth"] = handler_queue.qsize()
            return False
        state["preLaunchPumpDataHandlerQueued"] = int(
            state.get("preLaunchPumpDataHandlerQueued", 0)
        ) + 1
        state["preLaunchPumpDataHandlerQueueDepth"] = handler_queue.qsize()
        return True

    if callable(on_create):
        handler_tasks = [
            asyncio.create_task(
                _handle_create_queue(),
                name=f"sniper-pre-launch-pumpdata-handler-{index + 1}",
            )
            for index in range(PUMPDATA_CREATE_HANDLER_WORKERS)
        ]

    try:
        while True:
            try:
                settings = await settings_loader()
                if not worker_started:
                    worker_started = True
                    log.info("[Sniper] Pre-Launch PumpData worker started")
                enabled = bool(
                    isinstance(settings, dict)
                    and isinstance(settings.get("pre_launch_entry"), dict)
                    and settings["pre_launch_entry"].get("enabled") is True
                )
                if not enabled:
                    state["preLaunchShredEnabled"] = False
                    state["preLaunchShredStatus"] = "disabled"
                    if time.monotonic() - last_health_log >= 30:
                        log.info("[Sniper] Pre-Launch PumpData health enabled=false settings_status=%s",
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
                    thread = None
                    stop = None
                # PumpData is the primary CREATE feed and replaces ShredStream.
                # ShredStream credentials are intentionally ignored: they must not
                # change provider selection or route the worker back to ShredStream.
                state["preLaunchShredProvider"] = "pumpdata"
                state["preLaunchShredMissingEnv"] = []
                state["preLaunchShredConnected"] = False
                try:
                    await _pumpdata_create_feed(
                        _enqueue_create if callable(on_create) else None, state, seen,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as feed_exc:
                    state["preLaunchShredConnected"] = False
                    state["preLaunchShredStatus"] = "pumpdata_reconnecting"
                    state["preLaunchShredLastError"] = type(feed_exc).__name__
                    log.warning("[Sniper] Primary PumpData CREATE feed disconnected (%s); retrying", type(feed_exc).__name__)
                    await asyncio.sleep(2)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                state["preLaunchShredStatus"] = "reconnecting"
                state["preLaunchShredLastError"] = type(exc).__name__
                log.warning("[Sniper] Pre-Launch observer loop failed (%s)", type(exc).__name__)
                await asyncio.sleep(2)
    finally:
        if stop is not None:
            stop.set()
        for task in handler_tasks:
            task.cancel()
        if handler_tasks:
            await asyncio.gather(*handler_tasks, return_exceptions=True)
