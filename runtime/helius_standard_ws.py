from __future__ import annotations

import asyncio
import json
from collections import OrderedDict
import logging
import math
import os
import time
from urllib.parse import urlencode, urlsplit, urlunsplit

from aiohttp import ClientSession, ClientTimeout, WSMsgType
from soi.sources.pumpfun import extract_trade_events
from smart_money_neon_ingest import enqueue_smart_money_trade


log = logging.getLogger("zombcash.sniper.helius")
MINT_RE = __import__("re").compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")


class _BoundedTradeEventDeduper:
    """Bounded TTL cache keyed by the canonical on-chain event identity."""

    def __init__(self, *, max_items=4096, ttl_seconds=120.0, clock=time.monotonic):
        self.max_items = max(1, int(max_items))
        self.ttl_seconds = max(1.0, float(ttl_seconds))
        self.clock = clock
        self._seen = OrderedDict()

    @staticmethod
    def _key(signature, mint, event_index=0):
        return (str(signature or ""), str(mint or ""), int(event_index))

    def _purge(self):
        cutoff = self.clock() - self.ttl_seconds
        while self._seen:
            _key, seen_at = next(iter(self._seen.items()))
            if seen_at >= cutoff:
                break
            self._seen.popitem(last=False)

    def is_seen(self, signature, mint, event_index=0):
        self._purge()
        return self._key(signature, mint, event_index) in self._seen

    def mark_seen(self, signature, mint, event_index=0):
        self._purge()
        key = self._key(signature, mint, event_index)
        self._seen.pop(key, None)
        self._seen[key] = self.clock()
        while len(self._seen) > self.max_items:
            self._seen.popitem(last=False)

    def __len__(self):
        self._purge()
        return len(self._seen)


def _nonnegative_index(value):
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if parsed >= 0 else None


def _helius_rpc_url_from_env():
    """Prefer an explicit RPC URL; otherwise build the public mainnet endpoint from a key."""
    rpc_url = os.getenv("HELIUS_RPC_URL", "").strip()
    if rpc_url and _helius_ws_url_from_rpc(rpc_url):
        return rpc_url
    api_key = os.getenv("HELIUS_API_KEY", "").strip()
    if api_key:
        return "https://mainnet.helius-rpc.com/?" + urlencode({"api-key": api_key})
    return rpc_url


def _helius_ws_url_from_rpc(rpc_url: str):
    """Derive the Standard WSS endpoint without exposing the credential URL."""
    try:
        parts = urlsplit(str(rpc_url or "").strip())
    except Exception:
        return None
    if parts.scheme != "https" or not parts.hostname or "helius" not in parts.hostname.lower():
        return None
    return urlunsplit(("wss", parts.netloc, parts.path or "/", parts.query, ""))


def _quicknode_rpc_config_from_env():
    """Return QuickNode HTTP/WSS endpoints and optional x-token header."""
    rpc_url = os.getenv("QUICKNODE_RPC_URL", "").strip()
    token = os.getenv("QUICKNODE_AUTH_TOKEN", "").strip()
    try:
        parts = urlsplit(rpc_url)
    except Exception:
        return None, None, {}
    if parts.scheme != "https" or not parts.hostname:
        return None, None, {}
    ws_url = urlunsplit(("wss", parts.netloc, parts.path or "/", parts.query, ""))
    return rpc_url, ws_url, ({"x-token": token} if token else {})


def _select_trade_provider(helius_ws_url, quicknode_ws_url, helius_blocked_until=0, now=None):
    """Honor the temporary Helius circuit breaker and use QuickNode when available."""
    current_time = time.time() if now is None else float(now)
    if helius_ws_url and (not quicknode_ws_url or current_time >= float(helius_blocked_until or 0)):
        return "helius"
    if quicknode_ws_url:
        return "quicknode"
    return "helius" if helius_ws_url else "quicknode"


def _should_failover_helius(provider, quicknode_ws_url, error):
    """Identify Helius RPC failures that must escape the per-transaction handler."""
    return (
        provider == "helius"
        and bool(quicknode_ws_url)
        and str(error).startswith("helius_get_transaction_")
    )


def _number(value):
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _token_ui_amount(row):
    token = row.get("uiTokenAmount") if isinstance(row, dict) else None
    if not isinstance(token, dict):
        return None
    value = _number(token.get("uiAmountString"))
    if value is not None:
        return value
    raw = _number(token.get("amount"))
    try:
        decimals = int(token.get("decimals"))
    except (TypeError, ValueError):
        return None
    if raw is None or decimals < 0 or decimals > 18:
        return None
    return raw / (10 ** decimals)


def _normalize_helius_trade_event(transaction_result, mint: str, signature: str | None = None):
    """Conservatively derive a SOL-quoted trade from a parsed standard-RPC transaction.

    Transactions that create/delete the trader's token account, have ambiguous token
    owners, or lack a matching signer/native-SOL balance delta are deliberately skipped.
    """
    if not isinstance(transaction_result, dict) or not MINT_RE.fullmatch(str(mint or "")):
        return None
    meta = transaction_result.get("meta")
    tx = transaction_result.get("transaction")
    if not isinstance(meta, dict) or meta.get("err") is not None or not isinstance(tx, dict):
        return None
    logs = meta.get("logMessages")
    if not isinstance(logs, list) or not any(
        marker in str(line).lower()
        for line in logs
        for marker in ("instruction: buy", "instruction: sell", "instruction: swap")
    ):
        return None
    message = tx.get("message")
    if not isinstance(message, dict):
        return None
    account_keys = message.get("accountKeys")
    pre_lamports = meta.get("preBalances")
    post_lamports = meta.get("postBalances")
    if not isinstance(account_keys, list) or not isinstance(pre_lamports, list) or not isinstance(post_lamports, list):
        return None
    key_rows = []
    for item in account_keys:
        if isinstance(item, dict):
            key_rows.append((str(item.get("pubkey") or ""), bool(item.get("signer"))))
        else:
            key_rows.append((str(item or ""), False))
    pre_by_owner = {}
    post_by_owner = {}
    pre_indexes = {}
    post_indexes = {}
    for rows, target, indexes in (
        (meta.get("preTokenBalances"), pre_by_owner, pre_indexes),
        (meta.get("postTokenBalances"), post_by_owner, post_indexes),
    ):
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict) or row.get("mint") != mint:
                continue
            owner = str(row.get("owner") or "")
            amount = _token_ui_amount(row)
            if not owner or amount is None:
                continue
            target[owner] = target.get(owner, 0.0) + amount
            try:
                indexes.setdefault(owner, set()).add(int(row.get("accountIndex")))
            except (TypeError, ValueError):
                pass
    signer_owners = {pubkey for pubkey, signer in key_rows if pubkey and signer}
    deltas = []
    for owner in (set(pre_by_owner) | set(post_by_owner)) & signer_owners:
        if owner not in post_by_owner:
            # Closing the token account can refund rent to the wallet; skip it rather than
            # mistake the rent refund for SOL proceeds.
            continue
        delta = post_by_owner.get(owner, 0.0) - pre_by_owner.get(owner, 0.0)
        if abs(delta) > 0:
            deltas.append((owner, delta))
    if len(deltas) != 1:
        return None
    owner, token_delta = deltas[0]
    owner_indices = [i for i, (pubkey, signer) in enumerate(key_rows) if pubkey == owner and signer]
    if len(owner_indices) != 1:
        return None
    owner_index = owner_indices[0]
    if owner_index >= len(pre_lamports) or owner_index >= len(post_lamports):
        return None
    try:
        pre_sol_lamports = int(pre_lamports[owner_index])
        post_sol_lamports = int(post_lamports[owner_index])
        fee_lamports = int(meta.get("fee") or 0)
    except (TypeError, ValueError):
        return None
    fee_adjustment = fee_lamports if owner_index == 0 else 0
    rent_adjustment = 0
    if owner_index == 0:
        for account_index in post_indexes.get(owner, set()) - pre_indexes.get(owner, set()):
            if account_index < 0 or account_index >= len(pre_lamports) or account_index >= len(post_lamports):
                continue
            try:
                before_account_lamports = int(pre_lamports[account_index])
                after_account_lamports = int(post_lamports[account_index])
            except (TypeError, ValueError):
                continue
            if before_account_lamports == 0 and after_account_lamports > 0:
                rent_adjustment += after_account_lamports
    if token_delta > 0:
        side = "buy"
        sol_lamports = pre_sol_lamports - post_sol_lamports - fee_adjustment - rent_adjustment
    else:
        side = "sell"
        sol_lamports = post_sol_lamports - pre_sol_lamports + fee_adjustment
    token_amount = abs(token_delta)
    sol_amount = sol_lamports / 1_000_000_000
    if not math.isfinite(sol_amount) or not math.isfinite(token_amount) or sol_amount <= 0 or token_amount <= 0:
        return None
    price = sol_amount / token_amount
    if not math.isfinite(price) or price <= 0:
        return None
    tx_signatures = tx.get("signatures")
    tx_signature = str(signature or (tx_signatures[0] if isinstance(tx_signatures, list) and tx_signatures else "")).strip()
    if not tx_signature:
        return None
    try:
        block_time = float(transaction_result.get("blockTime"))
    except (TypeError, ValueError):
        block_time = 0
    now_ms = int(time.time() * 1000)
    if block_time > 0 and now_ms - int(block_time * 1000) > 30_000:
        return None
    # Use receive time: blockTime has only second precision and can precede the
    # launch timestamp by a few milliseconds, incorrectly excluding the first buy.
    event_at = now_ms
    return {
        "mint": mint,
        "signature": tx_signature[:128],
        "side": side,
        "solAmount": sol_amount,
        "tokenAmount": token_amount,
        "priceSol": price,
        "eventAt": event_at,
        "trader": owner[:64],
        "eventIndex": _nonnegative_index(transaction_result.get("eventIndex")) or 0,
        "slot": _nonnegative_index(transaction_result.get("slot")),
        "transactionIndex": _nonnegative_index(transaction_result.get("transactionIndex")),
        "orderVerified": (
            _nonnegative_index(transaction_result.get("slot")) is not None
            and _nonnegative_index(transaction_result.get("transactionIndex")) is not None
        ),
        "coverageComplete": transaction_result.get("coverageComplete") is True,
        "source": "helius_standard_ws",
    }


def _normalize_pumpfun_log_trade(event, mint: str, signature: str, event_index: int = 0):
    """Normalize a Pump.fun TradeEvent directly from logs; no getTransaction RPC required."""
    if not isinstance(event, dict) or event.get("mint") != mint or not MINT_RE.fullmatch(str(mint or "")):
        return None
    quote_mint = str(event.get("quote_mint") or "")
    if quote_mint not in ("11111111111111111111111111111111", "So11111111111111111111111111111111111111112"):
        return None
    try:
        sol_lamports = int(event.get("sol_amount"))
        token_raw = int(event.get("token_amount"))
    except (TypeError, ValueError):
        return None
    sol_amount = sol_lamports / 1_000_000_000
    token_amount = token_raw / 1_000_000
    if sol_amount <= 0 or token_amount <= 0:
        return None
    price = sol_amount / token_amount
    if not math.isfinite(price) or price <= 0:
        return None
    tx_signature = str(signature or "").strip()
    if not tx_signature:
        return None
    slot_value = _nonnegative_index(event.get("slot"))
    tx_index_value = _nonnegative_index(event.get("transaction_index", event.get("transactionIndex")))
    return {
        "mint": mint,
        "signature": tx_signature[:128],
        "eventIndex": int(event_index),
        "slot": slot_value,
        "transactionIndex": tx_index_value,
        "orderVerified": slot_value is not None and tx_index_value is not None,
        "coverageComplete": event.get("coverage_complete") is True,
        "side": "buy" if bool(event.get("is_buy")) else "sell",
        "solAmount": sol_amount,
        "tokenAmount": token_amount,
        "priceSol": price,
        "eventAt": int(time.time() * 1000),
        "trader": str(event.get("user") or "")[:64],
        "source": "helius_standard_ws",
    }


async def _consume_helius_frame_budget(supabase_request, frame_bytes: int, lookup: bool):
    """Do not impose a ZombieCash-side cap; let the configured Helius plan be used.

    Provider-side plan limits still apply. The worker may fall back to QuickNode
    if Helius itself returns a quota or rate-limit error.
    """
    return {"allowed": True, "providerQuotaEnforcedRemotely": True}


async def helius_trade_worker(launch_enabled, active_mints, mints_changed, supabase_request, state, *, priority_mints=None, persist_trade_event=None):
    """Use only Standard logsSubscribe, four mint filters, and persistent hard budgets."""
    backoff = 15
    seen_events = _BoundedTradeEventDeduper()
    while True:
        await launch_enabled.wait()
        helius_rpc_url = _helius_rpc_url_from_env()
        helius_ws_url = _helius_ws_url_from_rpc(helius_rpc_url)
        quicknode_rpc_url, quicknode_ws_url, provider_headers = _quicknode_rpc_config_from_env()
        provider = _select_trade_provider(
            helius_ws_url, quicknode_ws_url,
            state.get("heliusBudgetBlockedUntil", 0),
        )
        if provider == "quicknode":
            rpc_url, ws_url = quicknode_rpc_url, quicknode_ws_url
            if not ws_url:
                state.update({"heliusEnabled": False, "heliusConnected": False,
                              "heliusError": "helius_budget_blocked_no_quicknode_fallback"})
                if not state.get("quicknodeMissingLogged"):
                    log.warning("[Sniper] QuickNode WSS fallback unavailable: configure QUICKNODE_RPC_URL")
                    state["quicknodeMissingLogged"] = True
                await asyncio.sleep(60)
                continue
            state.update({"tradeFeedProvider": "quicknode", "quicknodeTradeConnected": False})
        else:
            rpc_url, ws_url = helius_rpc_url, helius_ws_url
            provider_headers = {}
            if not ws_url:
                state.update({"heliusEnabled": False, "heliusConnected": False,
                              "heliusError": "missing_or_invalid_helius_credentials"})
                if not state.get("heliusMissingKeyLogged"):
                    log.warning("[Sniper] Helius Standard WSS disabled: configure HELIUS_RPC_URL or HELIUS_API_KEY")
                    state["heliusMissingKeyLogged"] = True
                await asyncio.sleep(60)
                continue
            state.update({"tradeFeedProvider": "helius"})

        while launch_enabled.is_set():
            now_ms = int(time.time() * 1000)
            for mint, started_ms in list(active_mints.items()):
                if now_ms - int(started_ms) >= 60_000:
                    active_mints.pop(mint, None)
                    if priority_mints is not None:
                        priority_mints.discard(mint)
                    mints_changed.set()
            if active_mints:
                break
            mints_changed.clear()
            if active_mints:
                break
            await mints_changed.wait()
        if not launch_enabled.is_set():
            continue

        budget_blocked = False
        budget_rpc_failed = False
        try:
            timeout = ClientTimeout(total=None, connect=8)
            async with ClientSession(timeout=timeout) as session:
                async with session.ws_connect(
                    ws_url, headers=provider_headers, heartbeat=30,
                    receive_timeout=600, max_msg_size=262144
                ) as ws:
                    state.update({"heliusEnabled": provider == "helius",
                                  "heliusConnected": provider == "helius",
                                  "quicknodeTradeConnected": provider == "quicknode",
                                  "heliusConnectedAt": int(time.time() * 1000) if provider == "helius" else state.get("heliusConnectedAt"),
                                  "heliusError": None})
                    log.info("[Sniper] %s trade WSS connected (mint-specific logsSubscribe; max 4)", provider.capitalize())
                    request_id = 1
                    pending_requests = {}
                    subscribed = {}
                    subscription_mints = {}
                    while launch_enabled.is_set():
                        now_ms = int(time.time() * 1000)
                        for mint, started_ms in list(active_mints.items()):
                            if now_ms - int(started_ms) >= 60_000:
                                active_mints.pop(mint, None)
                                if priority_mints is not None:
                                    priority_mints.discard(mint)
                                mints_changed.set()
                        eligible = sorted(
                            (
                                (mint, int(started_ms))
                                for mint, started_ms in list(active_mints.items())
                                if MINT_RE.fullmatch(mint) and now_ms - int(started_ms) < 60_000
                            ),
                            key=lambda item: (item[0] not in (priority_mints or ()), item[1]),
                        )[:4]
                        desired = {mint for mint, _started_ms in eligible}
                        for pending_id, pending_mint in list(pending_requests.items()):
                            if pending_mint not in desired:
                                pending_requests.pop(pending_id, None)
                        if not desired:
                            await ws.close()
                            break
                        for mint, sub_id in list(subscribed.items()):
                            if mint not in desired:
                                await ws.send_json({
                                    "jsonrpc": "2.0", "id": request_id,
                                    "method": "logsUnsubscribe", "params": [sub_id],
                                })
                                request_id += 1
                                subscribed.pop(mint, None)
                                subscription_mints.pop(sub_id, None)
                        for mint in sorted(desired):
                            if (mint not in subscribed and mint not in pending_requests.values()
                                    and len(subscribed) + len(pending_requests) < 4):
                                pending_requests[request_id] = mint
                                await ws.send_json({
                                    "jsonrpc": "2.0", "id": request_id,
                                    "method": "logsSubscribe",
                                    "params": [{"mentions": [mint]}, {"commitment": "confirmed"}],
                                })
                                request_id += 1
                        try:
                            message = await asyncio.wait_for(ws.receive(), timeout=1.0)
                        except asyncio.TimeoutError:
                            continue
                        if message.type == WSMsgType.TEXT:
                            frame_bytes = len(message.data.encode("utf-8"))
                            try:
                                payload = json.loads(message.data)
                            except (TypeError, ValueError):
                                payload = None
                            signature = ""
                            mint_for_signature = ""
                            lookup = False
                            pumpfun_events = []
                            if isinstance(payload, dict) and payload.get("method") == "logsNotification":
                                params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
                                result = params.get("result") if isinstance(params.get("result"), dict) else {}
                                value = result.get("value") if isinstance(result.get("value"), dict) else {}
                                signature = str(value.get("signature") or "").strip()
                                mint_for_signature = subscription_mints.get(params.get("subscription"), "")
                                log_lines = value.get("logs") if isinstance(value.get("logs"), list) else []
                                if signature and mint_for_signature and value.get("err") is None:
                                    try:
                                        context = result.get("context") if isinstance(result.get("context"), dict) else {}
                                        slot_value = _nonnegative_index(context.get("slot"))
                                        tx_index_value = _nonnegative_index(value.get("transactionIndex"))
                                        pumpfun_events = [
                                            {**event,
                                             "slot": slot_value,
                                             "transaction_index": tx_index_value}
                                            for event in extract_trade_events(log_lines)
                                            if event.get("mint") == mint_for_signature
                                        ]
                                    except Exception:
                                        pumpfun_events = []
                                looks_like_dex_trade = any(
                                    marker in str(line).lower()
                                    for line in log_lines
                                    for marker in ("instruction: buy", "instruction: sell", "instruction: swap")
                                )
                                # Pump.fun is decoded from logs without a transaction lookup.
                                # Other DEX swaps use the conservative signer/token/SOL balance
                                # delta parser, scoped to this subscribed mint.
                                lookup = bool(signature and mint_for_signature and value.get("err") is None
                                              and not pumpfun_events and looks_like_dex_trade
                                              and not seen_events.is_seen(signature, mint_for_signature, 0))
                            try:
                                if provider == "helius":
                                    budget = await _consume_helius_frame_budget(
                                        supabase_request, frame_bytes, lookup
                                    )
                                else:
                                    budget = {"allowed": True, "provider": "quicknode"}
                                if isinstance(budget, dict) and budget.pop("lookupSkippedDueToBudget", False):
                                    lookup = False
                                    state["heliusLookupBudgetSkips"] = int(state.get("heliusLookupBudgetSkips", 0)) + 1
                            except Exception as exc:
                                state["heliusError"] = "budget_rpc_unavailable"
                                budget_rpc_failed = True
                                log.warning("[Sniper] Helius budget check failed (%s); stream stopped", type(exc).__name__)
                                await ws.close()
                                break
                            if not isinstance(budget, dict) or budget.get("allowed") is not True:
                                reason = str(budget.get("reason") if isinstance(budget, dict) else "invalid_budget_response")
                                state["heliusError"] = reason[:64]
                                log.warning("[Sniper] Helius stream stopped by hard usage budget reason=%s", reason[:64])
                                budget_blocked = True
                                await ws.close()
                                break
                            state["heliusBudget"] = budget
                            state["heliusMessagesReceived"] = int(state.get("heliusMessagesReceived", 0)) + 1
                            if isinstance(payload, dict):
                                response_id = payload.get("id")
                                if response_id in pending_requests and isinstance(payload.get("result"), int):
                                    mint = pending_requests.pop(response_id)
                                    subscribed[mint] = payload["result"]
                                    subscription_mints[payload["result"]] = mint
                                    log.info("[Sniper] Helius logsSubscribe accepted (active subscriptions=%s)", len(subscribed))
                                elif response_id in pending_requests and payload.get("error"):
                                    rejected_mint = pending_requests.pop(response_id, None)
                                    rpc_error = payload.get("error")
                                    if isinstance(rpc_error, dict):
                                        rpc_code = str(rpc_error.get("code") or "unknown")[:32]
                                        rpc_message = __import__("re").sub(r"\\s+", " ", str(rpc_error.get("message") or "no message")).strip()[:180]
                                    else:
                                        rpc_code = "unknown"
                                        rpc_message = "provider returned a non-object RPC error"
                                    state["heliusError"] = f"{provider}_logs_subscribe_rejected_{rpc_code}"[:80]
                                    log.warning(
                                        "[Sniper] %s logsSubscribe rejected code=%s message=%s mint=%s",
                                        provider.capitalize(), rpc_code, rpc_message,
                                        str(rejected_mint or "")[:64],
                                    )
                                    raise RuntimeError(f"{provider}_logsSubscribe_rejected_{rpc_code}")
                                if pumpfun_events and signature:
                                    normalized_events = []
                                    event_keys = []
                                    for event_index, event in enumerate(pumpfun_events):
                                        if seen_events.is_seen(signature, mint_for_signature, event_index):
                                            continue
                                        normalized = _normalize_pumpfun_log_trade(
                                            event, mint_for_signature, signature, event_index
                                        )
                                        if normalized:
                                            normalized_events.append(normalized)
                                            event_keys.append((signature, mint_for_signature, event_index))
                                        else:
                                            seen_events.mark_seen(signature, mint_for_signature, event_index)
                                            state["heliusTradesSkipped"] = int(state.get("heliusTradesSkipped", 0)) + 1
                                    if normalized_events:
                                        for normalized_event in normalized_events:
                                            enqueue_smart_money_trade(normalized_event, source="helius")
                                        if persist_trade_event is not None:
                                            for normalized_event, event_key in zip(normalized_events, event_keys):
                                                try:
                                                    await persist_trade_event(normalized_event, "helius")
                                                    seen_events.mark_seen(*event_key)
                                                except Exception as exc:
                                                    state["heliusTradesSkipped"] = int(state.get("heliusTradesSkipped", 0)) + 1
                                                    state["heliusError"] = type(exc).__name__
                                            state["heliusLastSignature"] = normalized_events[-1]["signature"][:128]
                                            if all(seen_events.is_seen(*event_key) for event_key in event_keys):
                                                state["heliusError"] = None
                                        else:
                                            try:
                                                if len(normalized_events) > 1:
                                                    persisted = await supabase_request(
                                                        "POST", "rpc/sniper_trade_upsert_batch",
                                                        payload={"p_events": normalized_events},
                                                    )
                                                    if not isinstance(persisted, dict) or persisted.get("accepted") != len(normalized_events):
                                                        raise RuntimeError("helius_batch_response_unavailable")
                                                    saved_count = len(normalized_events)
                                                    state["heliusTradeBatchRequests"] = int(state.get("heliusTradeBatchRequests", 0)) + 1
                                                    state["heliusTradeBatchEvents"] = int(state.get("heliusTradeBatchEvents", 0)) + len(normalized_events)
                                                else:
                                                    persisted = await supabase_request(
                                                        "POST", "rpc/sniper_trade_upsert",
                                                        payload={"p_event": normalized_events[0]},
                                                    )
                                                    if not isinstance(persisted, dict):
                                                        raise RuntimeError("helius_trade_response_unavailable")
                                                    saved_count = 0 if persisted.get("duplicate") else 1
                                                for event_key in event_keys:
                                                    seen_events.mark_seen(*event_key)
                                                state["heliusTradesPersisted"] = int(state.get("heliusTradesPersisted", 0)) + saved_count
                                                state["tradesReceived"] = int(state.get("tradesReceived", 0)) + saved_count
                                                if saved_count:
                                                    state["lastTradeAt"] = int(time.time() * 1000)
                                                state["heliusLastSignature"] = normalized_events[-1]["signature"][:128]
                                                state["heliusError"] = None
                                            except asyncio.CancelledError:
                                                raise
                                            except Exception as exc:
                                                state["heliusError"] = type(exc).__name__
                                                state["heliusTradesSkipped"] = int(state.get("heliusTradesSkipped", 0)) + len(normalized_events)
                                                log.warning("[Sniper] Helius Pump.fun batch persistence failed (%s); events remain retryable",
                                                            type(exc).__name__)
                                if lookup:
                                    state["heliusTransactionsLookedUp"] = int(state.get("heliusTransactionsLookedUp", 0)) + 1
                                    rpc_payload = {
                                        "jsonrpc": "2.0", "id": request_id,
                                        "method": "getTransaction",
                                        "params": [signature, {
                                            "encoding": "jsonParsed",
                                            "commitment": "confirmed",
                                            "maxSupportedTransactionVersion": 0,
                                        }],
                                    }
                                    request_id += 1
                                    try:
                                        async with session.post(
                                            rpc_url, json=rpc_payload, headers=provider_headers,
                                            timeout=ClientTimeout(total=8)
                                        ) as response:
                                            response_status = response.status
                                            response_body = await response.text()
                                        try:
                                            tx_response = json.loads(response_body)
                                        except (TypeError, ValueError) as decode_exc:
                                            state["heliusError"] = "get_transaction_non_json"
                                            log.warning(
                                                "[Sniper] %s getTransaction returned non-JSON HTTP %s",
                                                provider.capitalize(), response_status,
                                            )
                                            if provider == "helius" and quicknode_ws_url:
                                                state["heliusBudgetBlockedUntil"] = time.time() + 60
                                                state["tradeFeedProvider"] = "quicknode"
                                                raise RuntimeError("helius_get_transaction_non_json") from decode_exc
                                            continue
                                        if response_status != 200 or not isinstance(tx_response, dict) or tx_response.get("error"):
                                            state["heliusError"] = "get_transaction_failed"
                                            if provider == "helius" and quicknode_ws_url and response_status in (429, 502, 503, 504):
                                                state["heliusBudgetBlockedUntil"] = time.time() + 60
                                                state["tradeFeedProvider"] = "quicknode"
                                                raise RuntimeError(f"helius_get_transaction_http_{response_status}")
                                            continue
                                        if not launch_enabled.is_set():
                                            break
                                        normalized = _normalize_helius_trade_event(
                                            tx_response.get("result"), mint_for_signature, signature
                                        )
                                        if not normalized:
                                            seen_events.mark_seen(signature, mint_for_signature, 0)
                                            state["heliusTradesSkipped"] = int(state.get("heliusTradesSkipped", 0)) + 1
                                            continue
                                        enqueue_smart_money_trade(normalized, source="helius")
                                        if persist_trade_event is not None:
                                            await persist_trade_event(normalized, "helius")
                                            seen_events.mark_seen(signature, mint_for_signature, int(normalized.get("eventIndex", 0)))
                                            state["heliusLastSignature"] = signature[:128]
                                            state["heliusError"] = None
                                        else:
                                            persisted = await supabase_request(
                                                "POST", "rpc/sniper_trade_upsert",
                                                payload={"p_event": normalized},
                                            )
                                            if not isinstance(persisted, dict):
                                                raise RuntimeError("helius_trade_response_unavailable")
                                            seen_events.mark_seen(signature, mint_for_signature, int(normalized.get("eventIndex", 0)))
                                            if not persisted.get("duplicate"):
                                                state["heliusTradesPersisted"] = int(state.get("heliusTradesPersisted", 0)) + 1
                                                state["tradesReceived"] = int(state.get("tradesReceived", 0)) + 1
                                                state["lastTradeAt"] = int(time.time() * 1000)
                                            state["heliusLastSignature"] = signature[:128]
                                            state["heliusError"] = None
                                    except asyncio.CancelledError:
                                        raise
                                    except Exception as exc:
                                        if _should_failover_helius(provider, quicknode_ws_url, exc):
                                            raise
                                        state["heliusError"] = type(exc).__name__
                                        log.warning("[Sniper] Helius transaction processing failed (%s)", type(exc).__name__)
                        elif message.type == WSMsgType.ERROR:
                            raise ws.exception() or RuntimeError("Helius websocket error")
                        elif message.type in (WSMsgType.CLOSED, WSMsgType.CLOSE):
                            raise RuntimeError("Helius websocket closed")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            state["heliusError"] = type(exc).__name__
            if launch_enabled.is_set() and provider == "helius" and quicknode_ws_url:
                state["heliusBudgetBlockedUntil"] = time.time() + 60
                state["tradeFeedProvider"] = "quicknode"
                log.warning("[Sniper] Helius WSS failed (%s); switching trade feed to QuickNode for 60s", type(exc).__name__)
                await asyncio.sleep(1)
            elif launch_enabled.is_set():
                log.warning("[Sniper] %s trade WSS disconnected (%s); retry in %ss", provider.capitalize(), type(exc).__name__, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 300)
        finally:
            if provider == "helius":
                state["heliusConnected"] = False
            else:
                state["quicknodeTradeConnected"] = False
        if budget_blocked and provider == "helius":
            now = time.time()
            seconds_to_utc_reset = max(60, ((int(now) // 86400) + 1) * 86400 - now)
            state["heliusBudgetBlockedUntil"] = now + seconds_to_utc_reset
            state["tradeFeedProvider"] = "quicknode"
            log.warning("[Sniper] Helius budget exhausted; switching trade feed to QuickNode for %.0fs", seconds_to_utc_reset)
            await asyncio.sleep(1)
        elif budget_rpc_failed:
            if provider == "helius" and quicknode_ws_url:
                state["heliusBudgetBlockedUntil"] = time.time() + 60
                state["tradeFeedProvider"] = "quicknode"
                log.warning("[Sniper] Helius budget service unavailable; switching trade feed to QuickNode for 60s")
                await asyncio.sleep(1)
            else:
                await asyncio.sleep(60)
