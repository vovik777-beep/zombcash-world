"""Bounded, fail-closed Pump.fun first-buy history verification.

Uses only the already configured Helius or QuickNode HTTP RPC. It does not
submit transactions, inspect wallets' private data, or write to the database.
Coverage is true only when the launch and candidate signatures are found in a
complete getSignaturesForAddress slice and every distinct slot in that slice
is fetched and cross-checked against full block account keys.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any

from aiohttp import ClientTimeout
from soi.sources.pumpfun import extract_trade_events
from helius_standard_ws import (
    _helius_rpc_url_from_env,
    _quicknode_rpc_config_from_env,
    _normalize_pumpfun_log_trade,
)

MAX_SIGNATURE_ROWS = 1000
MAX_BLOCKS_PER_LAUNCH = 8
MAX_HISTORY_RPC_REQUESTS_PER_LAUNCH = 1 + MAX_BLOCKS_PER_LAUNCH
RPC_TIMEOUT_SECONDS = 8
RPC_MIN_INTERVAL_SECONDS = 0.5
_rpc_lock = asyncio.Lock()
_last_rpc_request_at = 0.0


def _rpc_endpoint(*, prefer_quicknode=False):
    quicknode, _ws, headers = _quicknode_rpc_config_from_env()
    helius = _helius_rpc_url_from_env()
    if prefer_quicknode and quicknode:
        return quicknode, "quicknode", headers
    if helius:
        return helius, "helius", {}
    if quicknode:
        return quicknode, "quicknode", headers
    return None, None, {}


async def _rpc(session, url: str, method: str, params: list, request_id: int, headers=None):
    global _last_rpc_request_at
    payload = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
    async with _rpc_lock:
        delay = RPC_MIN_INTERVAL_SECONDS - (time.monotonic() - _last_rpc_request_at)
        if delay > 0:
            await asyncio.sleep(delay)
        _last_rpc_request_at = time.monotonic()
        async with session.post(url, json=payload, headers=headers or {}, timeout=ClientTimeout(total=RPC_TIMEOUT_SECONDS)) as response:
            if response.status != 200:
                raise RuntimeError(f"rpc_http_{response.status}")
            body = await response.json(content_type=None)
    if not isinstance(body, dict) or body.get("error") or "result" not in body:
        raise RuntimeError("rpc_response_incomplete")
    return body["result"]


async def verify_first_buy_history(
    launch: dict[str, Any], session, *, through_signature: str,
    target_trader: str, state=None, now_ms=None,
):
    """Return canonical independent BUY events only when the full launch window is covered.

    RPC ceiling: one signatures request plus at most eight getBlock requests.
    The launch transaction is located in its block; buys in that same transaction
    are excluded because instruction-level create-vs-buy ordering is not proven.
    """
    state = state if isinstance(state, dict) else {}
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    mint = str(launch.get("mint") or "")
    launch_signature = str(launch.get("signature") or "")
    creator = str(launch.get("creator") or "")
    if not mint or not launch_signature or not creator or not through_signature or not target_trader:
        return {"complete": False, "events": [], "reason": "launch_or_target_identity_missing", "requests": 0}
    if through_signature == launch_signature:
        return {"complete": False, "events": [], "reason": "target_is_launch_transaction", "requests": 0}
    url, provider, headers = _rpc_endpoint(
        prefer_quicknode=float(state.get("heliusBudgetBlockedUntil") or 0) > time.time()
    )
    if not url:
        return {"complete": False, "events": [], "reason": "rpc_not_configured", "requests": 0}

    requests = 0
    try:
        signatures = await _rpc(
            session, url, "getSignaturesForAddress",
            [mint, {"limit": MAX_SIGNATURE_ROWS, "commitment": "confirmed"}], 1, headers,
        )
        requests += 1
        if not isinstance(signatures, list) or not signatures:
            raise RuntimeError("signature_history_empty")
        launch_index = next(
            (i for i, row in enumerate(signatures)
             if isinstance(row, dict) and row.get("signature") == launch_signature),
            None,
        )
        target_index = next(
            (i for i, row in enumerate(signatures)
             if isinstance(row, dict) and row.get("signature") == through_signature),
            None,
        )
        if launch_index is None:
            raise RuntimeError("launch_signature_outside_history_window")
        if target_index is None or target_index >= launch_index:
            raise RuntimeError("target_signature_outside_launch_window")
        if signatures[launch_index].get("err") is not None or signatures[target_index].get("err") is not None:
            raise RuntimeError("launch_or_target_transaction_failed")
        relevant = signatures[target_index:launch_index + 1]
        slots = sorted({
            int(row["slot"]) for row in relevant
            if isinstance(row, dict) and isinstance(row.get("slot"), int) and row["slot"] >= 0
        })
        if len(slots) == 0 or len(slots) > MAX_BLOCKS_PER_LAUNCH:
            raise RuntimeError("history_slot_budget_exceeded")
        if len(relevant) != len([row for row in relevant if isinstance(row, dict)
                                 and isinstance(row.get("signature"), str)
                                 and isinstance(row.get("slot"), int)]):
            raise RuntimeError("signature_history_malformed")

        blocks = {}
        for slot in slots:
            if requests >= MAX_HISTORY_RPC_REQUESTS_PER_LAUNCH:
                raise RuntimeError("history_rpc_budget_exceeded")
            block = await _rpc(
                session, url, "getBlock",
                [slot, {
                    "commitment": "confirmed",
                    "encoding": "json",
                    "transactionDetails": "full",
                    "rewards": False,
                    "maxSupportedTransactionVersion": 0,
                }],
                requests + 1, headers,
            )
            requests += 1
            if not isinstance(block, dict) or not isinstance(block.get("transactions"), list):
                raise RuntimeError("history_block_unavailable")
            blocks[slot] = block

        # Every address-history signature must be represented in its full block.
        tx_by_signature = {}
        for slot, block in blocks.items():
            for tx_index, txrow in enumerate(block["transactions"]):
                tx = txrow.get("transaction") if isinstance(txrow, dict) else None
                sigs = tx.get("signatures") if isinstance(tx, dict) else None
                if isinstance(sigs, list):
                    for signature in sigs:
                        if isinstance(signature, str):
                            tx_by_signature[signature] = (slot, tx_index, txrow)
        relevant_signatures = {row["signature"] for row in relevant}
        if len(relevant_signatures) != len(relevant):
            raise RuntimeError("history_duplicate_signature")
        ordered_locations = []
        for row in relevant:
            location = tx_by_signature.get(row["signature"])
            if location is None:
                raise RuntimeError("history_transaction_missing_from_block")
            ordered_locations.append(location[:2])
            txrow = location[2]
            tx = txrow.get("transaction") if isinstance(txrow, dict) else None
            message = tx.get("message") if isinstance(tx, dict) else None
            account_keys = message.get("accountKeys") if isinstance(message, dict) else None
            if not isinstance(account_keys, list):
                raise RuntimeError("history_transaction_account_keys_missing")
            keys = set()
            for key in account_keys:
                if isinstance(key, str):
                    keys.add(key)
                elif isinstance(key, dict) and isinstance(key.get("pubkey"), str):
                    keys.add(key["pubkey"])
            meta = txrow.get("meta") if isinstance(txrow, dict) else None
            loaded = meta.get("loadedAddresses") if isinstance(meta, dict) else None
            if isinstance(loaded, dict):
                for key in (loaded.get("writable") or []) + (loaded.get("readonly") or []):
                    if isinstance(key, str):
                        keys.add(key)
            if mint not in keys:
                raise RuntimeError("history_signature_does_not_reference_mint")

        # getSignaturesForAddress must be newest-to-oldest and match the block order.
        if any(ordered_locations[index] < ordered_locations[index + 1]
               for index in range(len(ordered_locations) - 1)):
            raise RuntimeError("history_signature_order_mismatch")

        # Independently scan every transaction in the covered blocks: if the mint
        # appears in its static or loaded account keys, its signature must be in the
        # address-history response. This catches an incomplete/truncated index.
        lower_order = min(ordered_locations)
        upper_order = max(ordered_locations)
        for slot, block in blocks.items():
            for tx_index, txrow in enumerate(block["transactions"]):
                if not (lower_order <= (slot, tx_index) <= upper_order):
                    continue
                tx = txrow.get("transaction") if isinstance(txrow, dict) else None
                message = tx.get("message") if isinstance(tx, dict) else None
                account_keys = message.get("accountKeys") if isinstance(message, dict) else None
                if not isinstance(account_keys, list):
                    raise RuntimeError("history_block_account_keys_missing")
                keys = set()
                for key in account_keys:
                    if isinstance(key, str):
                        keys.add(key)
                    elif isinstance(key, dict) and isinstance(key.get("pubkey"), str):
                        keys.add(key["pubkey"])
                meta = txrow.get("meta") if isinstance(txrow, dict) else None
                loaded = meta.get("loadedAddresses") if isinstance(meta, dict) else None
                if isinstance(loaded, dict):
                    for key in (loaded.get("writable") or []) + (loaded.get("readonly") or []):
                        if isinstance(key, str):
                            keys.add(key)
                if mint in keys:
                    sigs = tx.get("signatures") if isinstance(tx, dict) else None
                    if not isinstance(sigs, list) or not any(
                        isinstance(signature, str) and signature in relevant_signatures
                        for signature in sigs
                    ):
                        raise RuntimeError("history_address_index_incomplete")

        launch_loc = tx_by_signature.get(launch_signature)
        if launch_loc is None:
            raise RuntimeError("launch_transaction_missing_from_block")
        launch_slot, launch_tx_index, _launch_tx = launch_loc

        # Ensure the address history is a contiguous newest-to-launch window.
        # If the provider truncated the page before the launch event, the check above
        # fails; if any relevant transaction is absent from a block, it fails too.
        found = []
        launch_block_time = blocks[launch_slot].get("blockTime")
        try:
            launch_event_at = int(launch_block_time) * 1000
        except (TypeError, ValueError, OverflowError):
            raise RuntimeError("launch_block_time_missing")
        target_event_seen = False
        for row in relevant:
            signature = row["signature"]
            slot, tx_index, txrow = tx_by_signature[signature]
            if (slot, tx_index) <= (launch_slot, launch_tx_index):
                continue
            meta = txrow.get("meta") if isinstance(txrow, dict) else None
            if not isinstance(meta, dict):
                raise RuntimeError("history_transaction_meta_missing")
            if meta.get("err") is not None:
                continue
            logs = meta.get("logMessages")
            if not isinstance(logs, list):
                raise RuntimeError("history_transaction_logs_missing")
            trade_events = extract_trade_events(logs)
            mint_events = [event for event in trade_events if event.get("mint") == mint]
            for event_index, event in enumerate(mint_events):
                if event.get("is_buy") is not True:
                    continue
                trader = str(event.get("user") or "")
                if not trader or trader == creator or trader != target_trader:
                    continue
                normalized = _normalize_pumpfun_log_trade(
                    event, mint, signature, event_index
                )
                if not normalized:
                    raise RuntimeError("history_trade_decode_failed")
                block_time = blocks[slot].get("blockTime")
                try:
                    event_at = int(block_time) * 1000
                except (TypeError, ValueError, OverflowError):
                    raise RuntimeError("trade_block_time_missing")
                normalized.update({
                    "slot": slot,
                    "transactionIndex": tx_index,
                    "orderVerified": True,
                    "coverageComplete": True,
                    "historyVerified": True,
                    "eventAt": event_at,
                    "source": "helius_standard_ws",
                })
                found.append(normalized)
                if signature == through_signature and trader == target_trader:
                    target_event_seen = True

        if not target_event_seen:
            raise RuntimeError("target_trade_not_decoded")
        found.sort(key=lambda event: (
            int(event["slot"]), int(event["transactionIndex"]), int(event["eventIndex"])
        ))
        state["firstBuyHistoryRpcRequests"] = int(state.get("firstBuyHistoryRpcRequests", 0)) + requests
        state["firstBuyHistoryLastProvider"] = provider
        if not found:
            raise RuntimeError("target_wallet_buy_not_found")
        return {"complete": True, "events": found, "reason": None, "requests": requests,
                "launch_order": {
                    "slot": launch_slot, "transactionIndex": launch_tx_index,
                    "eventIndex": int(launch.get("eventIndex", 0) or 0),
                    "eventAt": launch_event_at,
                }}
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        state["firstBuyHistoryRpcRequests"] = int(state.get("firstBuyHistoryRpcRequests", 0)) + requests
        state["firstBuyHistoryIncomplete"] = int(state.get("firstBuyHistoryIncomplete", 0)) + 1
        state["firstBuyHistoryLastError"] = type(exc).__name__
        if provider == "helius" and str(exc) in {"rpc_http_429", "rpc_http_502", "rpc_http_503", "rpc_http_504"}:
            state["heliusBudgetBlockedUntil"] = time.time() + 60
        return {"complete": False, "events": [], "reason": type(exc).__name__, "requests": requests}
