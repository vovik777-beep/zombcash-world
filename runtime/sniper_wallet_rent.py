"""Explicit operator-approved, close-only rent return for the managed wallet.

The browser never provides accounts, a recipient, a key, or transaction bytes.
A fresh on-chain preview is bound to the approval hash; every item is rechecked
and durably locked before signing. A signed intent is never broadcast twice.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
from pathlib import Path
import time
import tempfile
import uuid
from datetime import datetime, timezone

from aiohttp import ClientSession, ClientTimeout

from solders.hash import Hash
from solders.keypair import Keypair
from solders.message import Message
from solders.pubkey import Pubkey
from solders.transaction import Transaction

from sniper_rent_reclaim import (
    WALLET, MAX_BATCH, MAX_FEE, ReclaimRejected, _accounts, _instructions,
    _verified_account, _account_diagnostic_reasons,
)
from sniper_wallet_withdrawal import TOKEN_PROGRAM, TOKEN_2022_PROGRAM
from sniper_wallet_reconciliation import wallet_transaction_delta

log = logging.getLogger("zombcash.wallet_rent")
CONTROL = "rpc/sniper_wallet_rent_control"
RESERVE_LAMPORTS = 5_000_000
# The exact snapshot and its progress survive API restarts on FadeHost /data.
# The authenticated client still drives each step; GET/status never signs.
BULK_PLAN_TTL = 45 * 60
_BULK_PLANS = {}
EXPIRED_ERROR = "expired_signature_absent_accounts_unchanged"
PLAN_DIR = Path(os.environ.get("SNIPER_RENT_PLAN_DIR", "/data/sniper-rent-plans-v1"))


def _rpc_error_detail(body, http_status):
    """Return bounded, non-secret JSON-RPC error detail for rent diagnostics."""
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict):
        code = error.get("code")
        message = error.get("message")
        detail = f"rpc_code={code} rpc_message={message}"
    elif http_status != 200:
        detail = f"http_status={http_status}"
    else:
        detail = "invalid_jsonrpc_response"
    return " ".join(str(detail).split())[:240]


async def _rent_rpc(method: str, params: list, *, timeout_seconds: int = 12):
    """Read/simulation RPC only; broadcasts use the durable signed failover below."""
    if method == "sendTransaction":
        raise ReclaimRejected("rent_broadcast_must_use_signed_failover")
    try:
        from sniper_execution import _solana_rpc_call
        return await asyncio.wait_for(
            _solana_rpc_call(method, params), timeout=timeout_seconds
        )
    except Exception as exc:
        detail = " ".join(str(exc).split())[:180]
        log.warning("Rent RPC read failover exhausted method=%s type=%s detail=%s",
                    method, type(exc).__name__, detail)
        raise ReclaimRejected(
            f"rent_rpc_{method.lower()}_unavailable:{type(exc).__name__}"
        ) from exc


async def _rent_send_signed_transaction(encoded: str, signature: str) -> str:
    """Broadcast one durable signed transaction through the approved RPC failover."""
    from sniper_execution import _send_signed_rpc

    payload = {"jsonrpc": "2.0", "id": 1, "method": "sendTransaction",
               "params": [encoded, {"encoding": "base64", "preflightCommitment": "confirmed",
                                    "maxRetries": 10, "skipPreflight": False}]}
    timeout = ClientTimeout(total=20, connect=5)
    try:
        async with ClientSession(timeout=timeout) as session:
            http_status, body, provider = await _send_signed_rpc(session, payload, signature)
    except Exception as exc:
        log.warning("Rent broadcast outcome unknown signature=%s error_type=%s",
                    signature, type(exc).__name__)
        raise ReclaimRejected("rent_rpc_sendtransaction_unavailable:BroadcastOutcomeUnknown") from exc

    if http_status != 200 or not isinstance(body, dict):
        log.warning("Rent broadcast outcome unknown signature=%s http=%s provider=%s",
                    signature, http_status, provider)
        raise ReclaimRejected("rent_rpc_sendtransaction_unavailable:BroadcastOutcomeUnknown")
    error = body.get("error")
    if error:
        code = error.get("code") if isinstance(error, dict) else None
        log.warning("Rent broadcast rejected signature=%s provider=%s rpc_code=%s",
                    signature, provider, code)
        raise ReclaimRejected("rent_rpc_sendtransaction_rejected")
    if body.get("result") != signature:
        log.warning("Rent broadcast acknowledgement mismatch signature=%s provider=%s",
                    signature, provider)
        raise ReclaimRejected("rent_broadcast_signature_mismatch")
    log.info("Rent broadcast acknowledged signature=%s provider=%s", signature, provider)
    return signature


def _plan_path(plan_id):
    if not isinstance(plan_id, str) or str(uuid.UUID(plan_id)) != plan_id:
        raise ValueError("invalid plan id")
    return PLAN_DIR / (plan_id + ".json")


def _save_plan(plan):
    # A failed write prevents initiating any new signing operation. A prior
    # signed request is always protected by the independent durable DB ledger.
    PLAN_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = _plan_path(plan["id"])
    snapshot = {key: value for key, value in plan.items() if key != "lock"}
    fd, name = tempfile.mkstemp(prefix=".plan-", dir=PLAN_DIR)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(snapshot, f, separators=(",", ":"), allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
        dir_fd = os.open(PLAN_DIR, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _get_plan(plan_id):
    try:
        path = _plan_path(plan_id)
        plan = _BULK_PLANS.get(plan_id)
        if plan is not None:
            return plan
        with path.open(encoding="utf-8") as f:
            plan = json.load(f)
        if plan.get("id") != plan_id or time.time() >= plan["expires"]:
            return None
        plan["lock"] = asyncio.Lock()
        _BULK_PLANS[plan_id] = plan
        return plan
    except (OSError, TypeError, KeyError, ValueError):
        return None


def _prune_plans(now, telegram_id):
    for key, plan in list(_BULK_PLANS.items()):
        if now >= plan["expires"] and not plan["lock"].locked():
            _BULK_PLANS.pop(key, None)
        elif (plan["telegram_id"] == int(telegram_id) and not plan["lock"].locked()
              and not plan["pending_id"] and (not plan.get("started") or plan["blocked"] or plan["index"] == len(plan["batches"]))):
            # A new explicit scan supersedes unused previews and old terminal plans.
            _plan_path(key).unlink(missing_ok=True)
            _BULK_PLANS.pop(key, None)
    if PLAN_DIR.is_dir():
        for path in PLAN_DIR.glob("*.json"):
            try:
                # Only delete snapshots older than their maximum lifetime.
                if now - path.stat().st_mtime > BULK_PLAN_TTL:
                    path.unlink(missing_ok=True)
            except OSError:
                pass



async def _control(req, telegram_id, action, **fields):
    payload = {"p_telegram_id": int(telegram_id), "p_action": action}
    payload.update({"p_" + key: value for key, value in fields.items()})
    result = await req("POST", CONTROL, payload=payload)
    if not isinstance(result, dict):
        raise ReclaimRejected("rent_ledger_unavailable")
    return result


def _public_status(row):
    if not isinstance(row, dict) or not row.get("request_id"):
        return None
    # Recheck signed requests frequently; expiry is decided by Solana block height,
    # never by a local wall-clock delay.
    retry_after = 3 if row.get("status") == "signed" else None
    return {
        "requestId": str(row["request_id"]),
        "status": row.get("status"),
        "signature": row.get("signature"),
        "accounts": len(row.get("items") or []),
        "feeLamports": row.get("fee_lamports"),
        "netLamports": row.get("net_lamports"),
        "error": row.get("error_code"),
        "recheckAfterSeconds": retry_after,
    }


def _is_active(row):
    if not isinstance(row, dict):
        return False
    if row.get("status") == "signed":
        return True
    if row.get("status") != "claimed":
        return False
    # An unsigned interrupted claim may be reclaimed by the DB after 3 minutes.
    try:
        updated = datetime.fromisoformat(str(row["updated_at"]).replace("Z", "+00:00"))
        return row.get("signature") is not None or (datetime.now(timezone.utc)-updated).total_seconds() <= 180
    except (KeyError, TypeError, ValueError):
        return True


def _safe_items(results, eligible):
    """Fail closed per mint: close only its sole, verified empty canonical ATA.

    A non-empty, non-canonical, duplicate, malformed, or unsupported account for
    an otherwise eligible mint blocks that mint from this reclaim snapshot.
    This deliberately prefers leaving rent behind over risking an untracked
    token balance or silently overlooking another account for the same mint.
    """
    eligible = set(eligible)
    candidates = {}
    blocked = set()
    seen_addresses = set()
    for result in results:
        values = result.get("value") if isinstance(result, dict) else None
        if not isinstance(values, list):
            raise ReclaimRejected("token_account_snapshot_unavailable")
        for row in values:
            # getTokenAccountsByOwner must return parseable account records. If
            # even one row is malformed, the inventory is not trustworthy enough
            # to authorize any close operation from this scan.
            try:
                account = row["account"]
                info = account["data"]["parsed"]["info"]
                mint = info["mint"]
                address = row["pubkey"]
                amount = info["tokenAmount"]["amount"]
            except (KeyError, TypeError, AttributeError) as exc:
                raise ReclaimRejected("token_account_snapshot_incomplete") from exc
            if mint not in eligible:
                continue
            if not isinstance(address, str) or address in seen_addresses:
                blocked.add(mint)
                candidates.pop(mint, None)
                continue
            seen_addresses.add(address)
            if amount != "0":
                blocked.add(mint)
                candidates.pop(mint, None)
                continue
            try:
                item = {"address": address, "mint": mint,
                        "program": account["owner"], "amount": "0",
                        "decimals": info["tokenAmount"]["decimals"], "rent": account["lamports"]}
                _verified_account(item, account, burn=False)
            except (KeyError, TypeError, ValueError, ReclaimRejected, AttributeError):
                blocked.add(mint)
                candidates.pop(mint, None)
                continue
            if mint in candidates:
                # More than one token account for the same eligible mint:
                # do not close either until the full account set is understood.
                blocked.add(mint)
                candidates.pop(mint, None)
            elif mint not in blocked:
                candidates[mint] = item
    return sorted((item for mint, item in candidates.items() if mint not in blocked),
                  key=lambda item: (-item["rent"], item["mint"], item["address"]))


def _untracked_mints_from_snapshot(results, tracked_mints):
    """Allow empty untracked mints into close-only verification, never into trades.

    _safe_items still requires one canonical, initialized, zero-balance ATA
    and blocks a mint if any sibling account is non-empty or unsupported.
    """
    tracked = set(tracked_mints)
    candidates = set()
    for result in results:
        values = result.get("value") if isinstance(result, dict) else None
        if not isinstance(values, list):
            raise ReclaimRejected("token_account_snapshot_unavailable")
        for row in values:
            try:
                info = row["account"]["data"]["parsed"]["info"]
                mint = info["mint"]
                amount = info["tokenAmount"]["amount"]
            except (KeyError, TypeError, AttributeError) as exc:
                raise ReclaimRejected("token_account_snapshot_incomplete") from exc
            if not isinstance(mint, str) or not isinstance(amount, str) or not amount.isdigit():
                raise ReclaimRejected("token_account_snapshot_incomplete")
            if mint not in tracked:
                candidates.add(mint)
    return candidates


def _preview_hash(items, fee):
    return hashlib.sha256(json.dumps({"wallet": WALLET, "items": items, "fee": fee},
                                     sort_keys=True, separators=(",", ":")).encode()).hexdigest()


async def _quote_batch(items, wallet_id):
    recent = await _rent_rpc("getLatestBlockhash", [{"commitment": "confirmed"}])
    blockhash = Hash.from_string(recent["value"]["blockhash"])
    last_valid_height = recent["value"].get("lastValidBlockHeight")
    if type(last_valid_height) is not int or last_valid_height <= 0:
        raise ReclaimRejected("rent_blockhash_expiry_unavailable")
    instructions = _instructions(items, burn=False)
    message = Message.new_with_blockhash(instructions, Pubkey.from_string(WALLET), blockhash)
    quote = await _rent_rpc("getFeeForMessage", [base64.b64encode(bytes(message)).decode("ascii"),
                                          {"commitment": "confirmed"}])
    fee = quote.get("value") if isinstance(quote, dict) else None
    gross = sum(item["rent"] for item in items)
    if type(fee) is not int or not 0 < fee <= MAX_FEE or gross <= fee:
        raise ReclaimRejected("rent_fee_quote_unavailable_or_not_profitable")
    balance = await _rent_rpc("getBalance", [WALLET, {"commitment": "confirmed"}])
    available = isinstance(balance, dict) and type(balance.get("value")) is int and balance["value"] >= fee + RESERVE_LAMPORTS
    return {"grossLamports": gross, "feeLamports": fee, "netLamports": gross-fee,
            "canExecute": bool(available)}, (items, blockhash, instructions, wallet_id, last_valid_height)


def _register_bulk_plan(telegram_id, wallet_id, items, fee):
    now = time.time()
    _prune_plans(now, telegram_id)
    # Bound stored previews; do not replace a signed/in-progress approval.
    if len(_BULK_PLANS) >= 12 or (PLAN_DIR.is_dir() and sum(1 for _ in PLAN_DIR.glob("*.json")) >= 24):
        raise ReclaimRejected("rent_bulk_plan_capacity_wait")
    plan_id = str(uuid.uuid4())
    batches = [items[i:i+MAX_BATCH] for i in range(0,len(items),MAX_BATCH)]
    gross = sum(item["rent"] for item in items)
    # Each close-only transaction has one signer. Requote before every send;
    # stop if the live fee exceeds the approved per-batch ceiling.
    fee_total = fee*len(batches)
    if gross <= fee_total:
        raise ReclaimRejected("rent_bulk_not_profitable")
    plan = {"id":plan_id,"telegram_id":int(telegram_id),"wallet_id":str(wallet_id),
        "batches":batches,"fee_cap":fee,"expires":now+BULK_PLAN_TTL,"index":0,
        "accounts":len(items),"gross":gross,"fee":0,"net":0,"confirmed":0,
        "pending_id":None,"last":None,"blocked":None,"attempt":0,"deferred":[],"started":False,"lock":asyncio.Lock()}
    _save_plan(plan)
    _BULK_PLANS[plan_id] = plan
    return {"bulkPlanId":plan_id,"bulkBatches":len(batches),"bulkFeeLamports":fee_total,
            "bulkNetLamports":gross-fee_total,"bulkAccounts":len(items),
            "bulkExpiresAt":int(plan["expires"]*1000)}


def _account_inventory(results, eligible_mints, tracked_mints, safe_items=None, position_statuses=None):
    """Return a complete read-only inventory and explicitly identify exact safe-close ATAs.

    Non-zero tracked token balances are always parked for review; untracked assets
    remain separate. Only addresses independently accepted by _safe_items are
    marked safeToClose. This report never authorizes or broadcasts a close.
    """
    eligible = set(eligible_mints)
    tracked = set(tracked_mints)
    safe_by_address = {item["address"]: item for item in (safe_items or [])}
    statuses_by_mint = position_statuses or {}
    rows = []
    counts = {"total": 0, "eligibleEmpty": 0, "safeToClose": 0,
              "trackedNonempty": 0, "parkedNonSolAssets": 0,
              "untracked": 0, "protectedOrUnsupported": 0, "unknown": 0}
    unknown = False
    seen = set()
    for result in results:
        values = result.get("value") if isinstance(result, dict) else None
        if not isinstance(values, list):
            raise ReclaimRejected("token_account_snapshot_unavailable")
        for row in values:
            counts["total"] += 1
            address = row.get("pubkey") if isinstance(row, dict) else None
            account = row.get("account") if isinstance(row, dict) else None
            try:
                info = account["data"]["parsed"]["info"]
                mint = info["mint"]
                amount = info["tokenAmount"]["amount"]
                decimals = info["tokenAmount"]["decimals"]
                program = account["owner"]
                lamports = account["lamports"]
                state = info.get("state")
                if (not isinstance(address, str) or not isinstance(mint, str)
                        or not isinstance(amount, str) or not amount.isdigit()
                        or type(decimals) is not int or not 0 <= decimals <= 18
                        or type(lamports) is not int or lamports < 0
                        or not isinstance(program, str)):
                    raise ValueError("invalid_account_fields")
            except (KeyError, TypeError, AttributeError, ValueError):
                unknown = True
                counts["unknown"] += 1
                rows.append({"address": address if isinstance(address, str) else None,
                             "status": "unknown", "bucket": "UNKNOWN",
                             "safeToClose": False})
                continue
            if address in seen:
                unknown = True
                counts["unknown"] += 1
                rows.append({"address": address, "mint": mint, "status": "duplicate_rpc_record",
                             "bucket": "UNKNOWN", "safeToClose": False})
                continue
            seen.add(address)
            position_state = statuses_by_mint.get(mint, [])
            if not isinstance(position_state, list):
                position_state = []
            item = safe_by_address.get(address)
            safe = bool(item and item.get("mint") == mint and amount == "0"
                        and state == "initialized" and mint in eligible)
            if safe:
                status = "safe_empty_canonical_ata"
                bucket = "SAFE TO CLOSE"
                counts["eligibleEmpty"] += 1
                counts["safeToClose"] += 1
            elif mint in tracked and amount != "0":
                status = "parked_non_sol_asset"
                bucket = "PARKED NON-SOL ASSETS"
                counts["trackedNonempty"] += 1
                counts["parkedNonSolAssets"] += 1
            elif mint not in tracked:
                status = "untracked_mint"
                bucket = "UNTRACKED NON-SOL ASSETS"
                counts["untracked"] += 1
            else:
                status = "tracked_not_reclaimable"
                bucket = "PROTECTED / NOT RECLAIMABLE"
                counts["protectedOrUnsupported"] += 1
            diagnostic_item = {"address": address, "mint": mint, "program": program,
                               "amount": amount, "decimals": decimals, "rent": lamports}
            diagnostic_reasons = _account_diagnostic_reasons(diagnostic_item, account)
            # Separate policy eligibility from account-integrity failures. A
            # closed-position mint outside the reclaim allowlist stays protected.
            if (not safe and mint in tracked and amount == "0" and mint not in eligible):
                diagnostic_reasons = [reason for reason in diagnostic_reasons
                                      if reason != "no_diagnostic_rejection_found"]
                diagnostic_reasons.append("mint_not_reclaim_eligible")
                diagnostic_reasons.sort()
            rows.append({"address": address, "mint": mint, "program": program,
                         "amount": amount, "decimals": decimals, "lamports": lamports,
                         "rentLamports": lamports,
                         "rentSol": f"{lamports / 1_000_000_000:.9f}",
                         "state": state, "positionStatuses": position_state,
                         "diagnosticReasons": diagnostic_reasons,
                         "status": status, "bucket": bucket, "safeToClose": safe})
    # Public Preview removes individual account rows, so expose only an
    # aggregate explanation for protected rows. Counts intentionally overlap:
    # one account may fail more than one independent safety/policy check.
    protection_reason_counts = {}
    protection_position_counts = {}
    for account_row in rows:
        if account_row.get("bucket") != "PROTECTED / NOT RECLAIMABLE":
            continue
        reasons = account_row.get("diagnosticReasons")
        if not isinstance(reasons, list) or not reasons:
            reasons = ["no_diagnostic_rejection_found"]
        for reason in reasons:
            key = str(reason)[:200]
            protection_reason_counts[key] = protection_reason_counts.get(key, 0) + 1
        statuses = account_row.get("positionStatuses")
        if isinstance(statuses, list):
            for status in statuses:
                key = str(status)[:100] or "unknown"
                protection_position_counts[key] = protection_position_counts.get(key, 0) + 1

    counts["protectionReasons"] = [
        {"reason": reason, "accounts": count}
        for reason, count in sorted(protection_reason_counts.items(),
                                    key=lambda entry: (-entry[1], entry[0]))
    ]
    counts["protectionPositionStatuses"] = [
        {"status": status, "accounts": count}
        for status, count in sorted(protection_position_counts.items(),
                                    key=lambda entry: (-entry[1], entry[0]))
    ]
    return {"counts": counts, "accounts": rows, "safeAccounts": [r for r in rows if r.get("safeToClose")],
            "hasUnknown": unknown}


def _validate_rent_program_snapshot(accounts, program):
    if not isinstance(accounts, list):
        raise ReclaimRejected("rent_program_account_snapshot_unavailable")
    seen = set()
    for row in accounts:
        try:
            account = row["account"]
            parsed = account["data"]["parsed"]
            info = parsed["info"]
            address = row["pubkey"]
            mint = info["mint"]
            amount = info["tokenAmount"]["amount"]
            decimals = info["tokenAmount"]["decimals"]
            if (not isinstance(address, str) or str(Pubkey.from_string(address)) != address
                    or address in seen or not isinstance(mint, str)
                    or str(Pubkey.from_string(mint)) != mint
                    or account["owner"] != program or account.get("executable") is not False
                    or parsed["type"] != "account" or info["owner"] != WALLET
                    or info.get("state") not in ("initialized", "frozen")
                    or not isinstance(amount, str) or not amount.isascii() or not amount.isdigit()
                    or len(amount) > 20 or int(amount) >= 2**64
                    or type(decimals) is not int or not 0 <= decimals <= 18
                    or type(account["lamports"]) is not int or account["lamports"] < 0):
                raise ValueError("invalid_program_account_snapshot_record")
            seen.add(address)
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise ReclaimRejected("rent_program_account_snapshot_incomplete") from exc
    return {"value": accounts}


_RENT_PUBLIC_RPC_URL = "https://solana.drpc.org"
_RENT_PUBLIC_RPC_LOCK = asyncio.Lock()
_RENT_PUBLIC_RPC_NEXT = 0.0
_RENT_PUBLIC_RPC_COOLDOWN = 0.0


async def _rent_public_owner_snapshot(program):
    """Independent public mainnet endpoint, rent inventory reads ONLY."""
    global _RENT_PUBLIC_RPC_NEXT, _RENT_PUBLIC_RPC_COOLDOWN
    if program not in (TOKEN_PROGRAM, TOKEN_2022_PROGRAM):
        raise ReclaimRejected("rent_token_program_invalid")
    from sniper_execution import _rpc_response_once
    async with _RENT_PUBLIC_RPC_LOCK:
        now = time.monotonic()
        if now < _RENT_PUBLIC_RPC_COOLDOWN:
            raise ReclaimRejected("rent_public_inventory_rpc_cooldown")
        if now < _RENT_PUBLIC_RPC_NEXT:
            await asyncio.sleep(_RENT_PUBLIC_RPC_NEXT - now)
        _RENT_PUBLIC_RPC_NEXT = time.monotonic() + 1.1
        payload = {"jsonrpc": "2.0", "id": 1, "method": "getTokenAccountsByOwner",
                   "params": [WALLET, {"programId": program},
                              {"encoding": "jsonParsed", "commitment": "confirmed"}]}
        try:
            async with ClientSession(timeout=ClientTimeout(total=8, connect=3)) as session:
                status, body, retry_after = await _rpc_response_once(
                    session, _RENT_PUBLIC_RPC_URL, {}, payload, deadline=6.0)
        except Exception as exc:
            _RENT_PUBLIC_RPC_COOLDOWN = time.monotonic() + 30
            log.warning("Rent independent public inventory RPC unavailable type=%s", type(exc).__name__)
            raise ReclaimRejected("rent_public_inventory_rpc_unavailable") from exc
        if status != 200 or not isinstance(body, dict) or body.get("error"):
            delay = 60.0
            if status == 429 and retry_after:
                try:
                    delay = max(delay, min(float(retry_after), 3600.0))
                except (TypeError, ValueError):
                    pass
            _RENT_PUBLIC_RPC_COOLDOWN = time.monotonic() + delay
            log.warning("Rent independent public inventory RPC rejected http=%s", status)
            raise ReclaimRejected("rent_public_inventory_rpc_unavailable")
        result = body.get("result")
        context = result.get("context") if isinstance(result, dict) else None
        if not isinstance(context, dict) or type(context.get("slot")) is not int or context["slot"] <= 0:
            raise ReclaimRejected("rent_public_inventory_rpc_invalid")
        validated = _validate_rent_program_snapshot(result.get("value"), program)
        log.info("Rent independent public inventory RPC succeeded program=%s accounts=%d",
                 program, len(validated["value"]))
        return {**validated, "context": context}


async def _wallet_token_program_snapshot(program):
    """Complete read-only owner inventory for one SPL token program.

    The indexed owner lookup is preferred. The fallback must enumerate all
    initialized/frozen token accounts, including noncanonical and funded
    siblings. Never substitute a list of known mints or an empty result for a
    failed scan: that would defeat the per-mint close-only safety policy.
    """
    if program not in (TOKEN_PROGRAM, TOKEN_2022_PROGRAM):
        raise ReclaimRejected("rent_token_program_invalid")
    try:
        result = await _rent_rpc("getTokenAccountsByOwner", [
            WALLET, {"programId": program},
            {"encoding": "jsonParsed", "commitment": "confirmed"},
        ])
        if isinstance(result, dict) and isinstance(result.get("value"), list):
            return result
        raise ReclaimRejected("token_account_snapshot_unavailable")
    except ReclaimRejected:
        log.warning("Rent wallet inventory owner lookup unavailable; trying filtered program accounts program=%s",
                    program)

    # The token owner is at offset 32. Token-2022 uses variable account sizes:
    # a 165-byte filter would silently omit extension-bearing sibling accounts.
    # tokenAccountState also identifies initialized/frozen accounts for RPC
    # owner indexes without limiting the account's size.
    filters = [{"memcmp": {"offset": 32, "bytes": WALLET}},
               {"dataSize": 165} if program == TOKEN_PROGRAM else "tokenAccountState"]
    try:
        accounts = await _rent_rpc("getProgramAccounts", [
            program, {"encoding": "jsonParsed", "commitment": "confirmed", "filters": filters},
        ])
    except ReclaimRejected:
        # All configured indexed providers failed. This dedicated endpoint
        # handles only the explicit operator inventory, never trading/relay.
        return await _rent_public_owner_snapshot(program)
    validated = _validate_rent_program_snapshot(accounts, program)
    log.info("Rent wallet inventory filtered program accounts succeeded program=%s accounts=%d",
             program, len(accounts))
    return validated


async def _build_close_preview(telegram_id, req, *, include_bulk=False):
    db = await _control(req, telegram_id, "scan")
    if db.get("ok") is not True or db.get("public_key") != WALLET:
        raise ReclaimRejected("rent_managed_wallet_not_allowlisted")
    if _is_active(db.get("request")) or db.get("withdrawal_active") is True:
        return {"ok": True, "wallet": WALLET, "canExecute": False,
                "reason": "existing_request_or_withdrawal",
                "request": _public_status(db.get("request"))}, None
    eligible = db.get("eligible_mints")
    if not isinstance(eligible, list):
        raise ReclaimRejected("rent_ledger_unavailable")
    # Both token programs must succeed before inventory persistence or approval.
    # A partial/failed scan must never look like an empty wallet.
    results = await asyncio.gather(*[
        _wallet_token_program_snapshot(program)
        for program in (TOKEN_PROGRAM, TOKEN_2022_PROGRAM)
    ])
    # Compare chain inventory against every mint recorded in the wallet ledger,
    # not only the closed-position allowlist used to authorize reclaim.
    ledger_inventory = await req("POST", "rpc/sniper_wallet_rent_inventory",
                                  payload={"p_telegram_id": int(telegram_id)})
    if not isinstance(ledger_inventory, dict) or ledger_inventory.get("ok") is not True:
        raise ReclaimRejected("rent_ledger_inventory_unavailable")
    ledger_rows = ledger_inventory.get("mints")
    if not isinstance(ledger_rows, list):
        raise ReclaimRejected("rent_ledger_inventory_unavailable")
    tracked_mints = {row.get("mint") for row in ledger_rows
                     if isinstance(row, dict) and isinstance(row.get("mint"), str)}
    position_statuses = {row["mint"]: row.get("statuses", [])
                         for row in ledger_rows
                         if isinstance(row, dict) and isinstance(row.get("mint"), str)}
    try:
        # Mints absent from every trade position are not fabricated into
        # the trade ledger. Their zero-balance token accounts may still be
        # reclaimed after the same canonical ATA / owner / program / duplicate
        # checks. Any non-zero or sibling account blocks that mint in _safe_items.
        reclaim_eligible = set(eligible) | _untracked_mints_from_snapshot(results, tracked_mints)
        all_items = _safe_items(results, reclaim_eligible)
        # Only exact addresses accepted by the close-only verifier become safe.
        inventory = _account_inventory(results, reclaim_eligible, tracked_mints,
                                       safe_items=all_items,
                                       position_statuses=position_statuses)
        # Count only accounts that passed the exact same canonical-ATA and
        # single-account checks used by Reclaim, not merely empty eligible mints.
        inventory["counts"]["eligibleEmpty"] = len(all_items)
    except ReclaimRejected:
        # Keep the read-only inventory visible, but never authorize a partial scan.
        all_items = []
        inventory = _account_inventory(results, eligible, tracked_mints,
                                       safe_items=(),
                                       position_statuses=position_statuses)
        inventory["counts"]["eligibleEmpty"] = 0
        inventory["counts"]["safeToClose"] = 0
        inventory["safeAccounts"] = []
        inventory["hasUnknown"] = True
        inventory["counts"]["unknown"] += 1
    # If any account could not be fully decoded, the inventory is incomplete:
    # expose the report but prohibit this preview from authorizing any close.
    if inventory["hasUnknown"]:
        all_items = []
    else:
        # Persist only a complete, fully decoded chain snapshot. The RPC keeps
        # this inventory separate from trade positions/PnL and replaces the
        # current snapshot atomically for this managed wallet.
        persisted = await req("POST", "rpc/sniper_wallet_asset_inventory_sync",
                              payload={"p_telegram_id": int(telegram_id),
                                       "p_accounts": inventory["accounts"]})
        if not isinstance(persisted, dict) or persisted.get("ok") is not True:
            raise ReclaimRejected("wallet_asset_inventory_persist_failed")
    items = all_items[:MAX_BATCH]
    total = sum(item["rent"] for item in all_items)
    if not items:
        return {"ok": True, "wallet": WALLET, "accounts": 0, "totalAccounts": 0,
                "grossLamports": 0, "totalGrossLamports": 0, "feeLamports": 0,
                "netLamports": 0, "canExecute": False, "inventory": inventory,
                "reason": "inventory_incomplete" if inventory["hasUnknown"] else "no_eligible_empty_accounts",
                "request": _public_status(db.get("request"))}, None
    quote, bundle = await _quote_batch(items, db["wallet_id"])
    response = {"ok": True, "wallet": WALLET, "accounts": len(items), "totalAccounts": len(all_items),
                **quote, "totalGrossLamports": total, "inventory": inventory,
                "canExecute": bool(quote["canExecute"] and not inventory["hasUnknown"]),
                "reason": ("inventory_incomplete" if inventory["hasUnknown"] else
                           None if quote["canExecute"] else "fee_reserve_unavailable"),
                "previewId": _preview_hash(items, quote["feeLamports"]),
                "request": _public_status(db.get("request"))}
    if include_bulk and quote["canExecute"]:
        response.update(_register_bulk_plan(telegram_id, db["wallet_id"], all_items, quote["feeLamports"]))
    return response, bundle


async def rent_preview(telegram_id, req):
    response, _ = await _build_close_preview(telegram_id, req, include_bulk=True)
    # The browser needs aggregate counts and the opaque preview/plan identifiers,
    # never per-account mint IDs or token-account addresses. Keep detailed
    # inventory server-side for validation and execution.
    inventory = response.get("inventory")
    if isinstance(inventory, dict):
        inventory.pop("accounts", None)
        inventory.pop("safeAccounts", None)
    return response


async def _reconcile(telegram_id, req, row):
    sig = row.get("signature")
    if row.get("status") != "signed" or not isinstance(sig, str) or not sig:
        return _public_status(row)
    request_id = row["request_id"]
    result = await _rent_rpc("getSignatureStatuses", [[sig], {"searchTransactionHistory": True}])
    values = result.get("value") if isinstance(result, dict) else None
    # A malformed or incomplete provider response is not proof of absence.
    if not isinstance(values, list) or len(values) != 1:
        return _public_status(row)
    status = values[0]
    if status is None:
        # Never infer expiry from a timeout. Require on-chain blockhash expiry,
        # both history lookups absent, and unchanged accounts.
        try:
            last_height = row.get("last_valid_block_height")
            if type(last_height) is int:
                # A Solana transaction is expired by block height, not elapsed
                # wall-clock time. Once finalized height passes lastValidBlockHeight,
                # independently verify history absence and unchanged close targets.
                height = await _rent_rpc("getBlockHeight", [{"commitment": "finalized"}])
                if type(height) is int and height > last_height:
                    probe = await _rent_rpc("getTransaction", [sig, {"encoding": "json", "commitment": "confirmed",
                                                               "maxSupportedTransactionVersion": 0}])
                    if probe is None:
                        items = row.get("items")
                        accounts = await _accounts(items) if isinstance(items, list) else None
                        if not isinstance(accounts, list) or len(accounts) != len(items):
                            return _public_status(row)
                        for item, account in zip(items, accounts):
                            _verified_account(item, account, burn=False)
                        released = await _control(req, telegram_id, "abandon_expired", request_id=request_id,
                                                  signature=sig, block_height=height)
                        if released.get("ok") is True:
                            return _public_status({**row, "status": "skipped", "error_code": EXPIRED_ERROR})
        except Exception:
            pass
        return _public_status(row)
    if not isinstance(status, dict) or status.get("confirmationStatus") not in ("confirmed", "finalized"):
        return _public_status(row)
    if status.get("err") is not None:
        updated = await _control(req, telegram_id, "fail", request_id=request_id, signature=sig)
        if updated.get("ok") is True:
            row = {**row, "status": "failed", "error_code": "confirmed_chain_failure"}
        return _public_status(row)
    transaction = await _rent_rpc("getTransaction", [sig, {"encoding": "json", "commitment": "confirmed",
                                                    "maxSupportedTransactionVersion": 0}])
    if not isinstance(transaction, dict) or type(transaction.get("slot")) is not int:
        return _public_status(row)
    delta = wallet_transaction_delta(transaction, WALLET, sig, transaction["slot"])
    gross = sum(int(item["rent"]) for item in row["items"])
    if (delta.failed or delta.delta_lamports <= 0 or delta.fee_lamports != int(row["fee_lamports"])
            or delta.delta_lamports + delta.fee_lamports != gross):
        log.warning("Rent reconciliation delta mismatch request_id=%s signature=%s failed=%s delta=%s fee=%s expected_fee=%s gross=%s",
                    request_id, sig, delta.failed, delta.delta_lamports, delta.fee_lamports,
                    row.get("fee_lamports"), gross)
        return _public_status(row)
    if any(account is not None for account in await _accounts(row["items"])):
        return _public_status(row)
    confirmed = await _control(req, telegram_id, "confirm", request_id=request_id, signature=sig,
                               fee=delta.fee_lamports, net=delta.delta_lamports)
    if confirmed.get("ok") is not True:
        return _public_status(row)
    # Journal exactly the on-chain delta. Failure does not resubmit the transaction.
    try:
        await req("POST", "rpc/sniper_wallet_transaction_upsert", payload={
            "p_telegram_id": int(telegram_id), "p_wallet_id": row["wallet_id"], "p_signature": sig,
            "p_slot": delta.slot, "p_block_time": transaction.get("blockTime"),
            "p_net_lamports": delta.delta_lamports, "p_fee_lamports": delta.fee_lamports,
            "p_direction": "incoming", "p_accounting_status": "confirmed"})
    except Exception:
        log.warning("Rent confirmed; wallet activity scanner will reconcile its signature")
    return _public_status({**row, "status": "confirmed", "net_lamports": delta.delta_lamports})


async def rent_status(telegram_id, req):
    try:
        db = await _control(req, telegram_id, "status")
    except Exception as exc:
        log.warning("Rent status ledger lookup failed error_type=%s",
                    type(exc).__name__)
        raise ReclaimRejected(
            "rent_status_ledger_unavailable:" + type(exc).__name__) from exc
    row = db.get("request")
    try:
        status = await _reconcile(telegram_id, req, row) if isinstance(row, dict) else None
    except Exception as exc:
        log.warning("Rent status reconciliation failed request_id=%s error_type=%s",
                    str(row.get("request_id", ""))[:64] if isinstance(row, dict) else "none",
                    type(exc).__name__)
        # Status remains readable even when the optional on-chain reconciliation
        # is temporarily unavailable; never convert that into a fake expiry.
        status = _public_status(row)
    return {"ok": True, "request": status}


async def rent_execute(telegram_id, body, req):
    if isinstance(body,dict) and body.get("confirmation") == "RECLAIM ALL EMPTY ACCOUNTS":
        return await _rent_bulk_step(telegram_id, body, req)
    if not isinstance(body, dict) or body.get("confirmation") != "RECLAIM EMPTY ACCOUNTS":
        raise ReclaimRejected("explicit_rent_confirmation_required")
    try:
        request_id = str(uuid.UUID(str(body.get("requestId", ""))))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ReclaimRejected("rent_request_id_invalid") from exc
    # Do not reuse a signed transaction or use any accounts/recipient supplied by the client.
    prior = await _control(req, telegram_id, "status")
    if isinstance(prior.get("request"), dict) and str(prior["request"].get("request_id")) == request_id:
        return await rent_status(telegram_id, req)
    preview, bundle = await _build_close_preview(telegram_id, req)
    if not preview.get("canExecute") or bundle is None or preview.get("previewId") != body.get("previewId"):
        raise ReclaimRejected("rent_preview_changed_refresh_required")
    return await _execute_close_bundle(telegram_id, req, request_id, preview, bundle)


def _validate_send_signature(result, expected):
    """Reject malformed or mismatched sendTransaction acknowledgements."""
    if not isinstance(result, str) or result != expected:
        raise ReclaimRejected("rent_broadcast_signature_mismatch")
    return result


async def _execute_close_bundle(telegram_id, req, request_id, preview, bundle):
    items, blockhash, instructions, wallet_id, last_valid_height = bundle
    claim = await _control(req, telegram_id, "claim", request_id=request_id, items=items, fee=preview["feeLamports"])
    if claim.get("new_claim") is not True or str(claim.get("request_id")) != request_id:
        return {"ok": False, "request": _public_status(claim), "error": claim.get("error") or "another_rent_request_exists"}
    if str(claim.get("wallet_id")) != str(wallet_id) or claim.get("items") != items or int(claim.get("fee_lamports") or 0) != preview["feeLamports"]:
        raise ReclaimRejected("rent_ledger_manifest_mismatch")
    signed = False
    try:
        for item, account in zip(items, await _accounts(items)):
            _verified_account(item, account, burn=False)
        secret = await req("POST", "rpc/sniper_wallet_secret", payload={"p_telegram_id": int(telegram_id)})
        key = Keypair.from_base58_string(secret)
        if str(key.pubkey()) != WALLET:
            raise ReclaimRejected("rent_wallet_signer_mismatch")
        transaction = Transaction.new_signed_with_payer(instructions, key.pubkey(), [key], blockhash)
        raw = bytes(transaction)
        signature = str(transaction.signatures[0])
        del secret, key
        if len(raw) > 1232:
            raise ReclaimRejected("rent_transaction_too_large")
        encoded = base64.b64encode(raw).decode("ascii")
        sim = await _rent_rpc("simulateTransaction", [encoded, {"encoding": "base64", "sigVerify": True,
                                                           "commitment": "confirmed"}])
        sim_value = sim.get("value") if isinstance(sim, dict) else None
        if not isinstance(sim_value, dict) or sim_value.get("err") is not None:
            raise ReclaimRejected("rent_simulation_failed")
        # Durable, acknowledged state is mandatory BEFORE the only allowed send.
        mark = await _control(req, telegram_id, "sign", request_id=request_id, signature=signature, block_height=last_valid_height)
        if mark.get("ok") is not True:
            raise ReclaimRejected("rent_ledger_changed_before_broadcast")
        signed = True
        row = {**claim, "status": "signed", "signature": signature, "last_valid_block_height": last_valid_height,
               "updated_at": datetime.now(timezone.utc).isoformat()}
        try:
            # Forward this exact signed transaction while its blockhash is valid.
            # Never sign a replacement until on-chain expiry is independently proven.
            sent_signature = await _rent_send_signed_transaction(encoded, signature)
            _validate_send_signature(sent_signature, signature)
            log.info("Rent broadcast acknowledged request_id=%s signature=%s", request_id, signature)
        except Exception as exc:
            # An RPC timeout is not proof of rejection; retain the durable signed lock.
            detail = str(exc).replace("\n", " ")[:240]
            log.warning("Rent broadcast uncertain request_id=%s signature=%s error_type=%s error=%s",
                        request_id, signature, type(exc).__name__, detail)
        # One bounded fast check; the existing status endpoint handles the
        # subsequent reconciliation. A timeout is never a rejection or resend.
        try:
            result = await asyncio.wait_for(_reconcile(telegram_id, req, row), timeout=6)
            if result and result.get("status") != "signed":
                return {"ok": result.get("status") == "confirmed", "request": result}
        except Exception as exc:
            log.warning("Rent initial reconciliation deferred request_id=%s signature=%s error_type=%s",
                        request_id, signature, type(exc).__name__)
        return {"ok": False, "request": _public_status(row),
                "error": "rent_confirmation_pending_do_not_resend"}
    except Exception as exc:
        if not signed:
            # 'skip' is conditional on NULL signature. If a signing RPC committed
            # but its response was lost, this cannot release the signed lock.
            try:
                await _control(req, telegram_id, "skip", request_id=request_id, error=type(exc).__name__)
            except Exception:
                pass
        raise



def _bulk_request_deferrable(request):
    if not isinstance(request, dict):
        return False
    status, error = request.get("status"), request.get("error")
    if status == "skipped":
        # No signature means the durable ledger confirms nothing was broadcast.
        return error == EXPIRED_ERROR or not request.get("signature")
    # A finalized on-chain execution error is terminal; the old signature is
    # never replayed, and a fresh full scan may reconsider still-empty accounts.
    return status == "failed" and error == "confirmed_chain_failure"


def _bulk_state(plan, status, *, error=None, request=None):
    total_batches = len(plan["batches"])
    deferred = plan.get("deferred", [])
    deferred_accounts = sum(int(item.get("accountCount", 0)) for item in deferred)
    waiting_batches = 1 if plan.get("pending_id") else 0
    failed_batches = len(deferred) + (1 if plan.get("blocked") and not waiting_batches else 0)
    successful_batches = max(0, int(plan["index"]) - len(deferred))
    remaining_batches = max(0, total_batches - int(plan["index"]) - waiting_batches)
    return {"ok":status in ("running","complete","retry"),"bulk":{
        "status":status,"nextBatch":plan["index"],"totalBatches":total_batches,
        "confirmedAccounts":plan["confirmed"],"successfulBatches":successful_batches,
        "successfulAccounts":plan["confirmed"],"waitingBatches":waiting_batches,
        "failedBatches":failed_batches,"deferredBatches":len(deferred),
        "deferredAccounts":deferred_accounts,"remainingBatches":remaining_batches,
        "totalAccounts":plan["accounts"],
        "netLamports":plan["net"],"feeLamports":plan["fee"],"grossLamports":plan["gross"],
        "error":error,"expiresAt":int(plan["expires"]*1000)}, "request":request or plan["last"],"error":error}


def _advance_bulk(plan, request):
    items = plan["batches"][plan["index"]]
    gross = sum(item["rent"] for item in items)
    fee, net = request.get("feeLamports"), request.get("netLamports")
    if (request.get("requestId") != plan["pending_id"] or request.get("status") != "confirmed"
            or request.get("accounts") != len(items) or type(fee) is not int or type(net) is not int
            or not 0 < fee <= plan["fee_cap"] or net <= 0 or net+fee != gross):
        plan["blocked"] = "rent_bulk_receipt_mismatch"
        _save_plan(plan)
        return _bulk_state(plan,"blocked",error=plan["blocked"],request=request)
    plan["index"] += 1
    plan["confirmed"] += len(items)
    plan["fee"] += fee
    plan["net"] += net
    plan["last"] = request
    plan["pending_id"] = None
    plan["attempt"] = 0
    plan["blocked"] = None
    _save_plan(plan)
    return _bulk_state(plan,"complete" if plan["index"]==len(plan["batches"]) else "running")


async def _rent_bulk_step(telegram_id, body, req):
    # No account/recipient/fee supplied by the browser. All come from the
    # server-issued exact snapshot, and each batch still uses the durable DB claim.
    plan_id = body.get("bulkPlanId")
    index = body.get("batchIndex")
    plan = _get_plan(plan_id)
    if (not plan or plan["telegram_id"]!=int(telegram_id) or type(index) is not int
            or index<0 or time.time()>=plan["expires"]):
        raise ReclaimRejected("rent_bulk_plan_expired_recalculate")
    async with plan["lock"]:
        if time.time()>=plan["expires"]:
            raise ReclaimRejected("rent_bulk_plan_expired_recalculate")
        if plan["index"]==len(plan["batches"]):
            return _bulk_state(plan,"complete")
        if index < plan["index"]:
            # The previous HTTP response may have been lost after confirmation.
            # Return the durable cursor without signing anything.
            return _bulk_state(plan,"running")
        if index > plan["index"]:
            return _bulk_state(plan,"blocked",error="rent_bulk_step_out_of_order")
        if plan["pending_id"]:
            # Reconcile existing signature only. Never repeat a send even if the
            # caller lost the original HTTP response or refreshed its page.
            result=await rent_status(telegram_id,req)
            request=result.get("request")
            if not request or request.get("requestId")!=plan["pending_id"]:
                plan["blocked"]="rent_bulk_pending_receipt_unavailable"
                _save_plan(plan)
                return _bulk_state(plan,"blocked",error=plan["blocked"])
            if request.get("status")=="confirmed":
                return _advance_bulk(plan,request)
            if request.get("status") in ("claimed","signed"):
                return _bulk_state(plan,"pending",request=request,error="rent_confirmation_pending_do_not_resend")
            if _bulk_request_deferrable(request):
                # The exact signed transaction is proven expired and absent;
                # it is safe to defer this batch and continue with independent
                # batches. A later fresh wallet scan will rediscover any still-
                # eligible empty ATAs. Never replay the old signed transaction.
                plan.setdefault("deferred", []).append({
                    "batchIndex": plan["index"],
                    "requestId": plan["pending_id"],
                    "accountCount": len(plan["batches"][plan["index"]]),
                    "reason": request.get("error"),
                })
                plan["last"] = request
                plan["pending_id"] = None
                plan["attempt"] = 0
                plan["index"] += 1
                plan["blocked"] = None
                _save_plan(plan)
                return _bulk_state(
                    plan, "complete" if plan["index"] == len(plan["batches"]) else "running",
                    request=request,
                )
            plan["blocked"]="rent_bulk_batch_not_confirmed"
            _save_plan(plan)
            return _bulk_state(plan,"blocked",request=request,error=plan["blocked"])
        # A previous delayed/confirmed response may have marked the local bulk
        # plan blocked before rent_status reconciled the durable ledger. Always
        # reconcile the exact pending request before honoring a recoverable
        # confirmation-timeout block. This path never signs or broadcasts.
        if plan["blocked"]:
            return _bulk_state(plan,"blocked",error=plan["blocked"])
        # First recheck wallet and prior operation. All account eligibility is
        # independently enforced by the existing claim function inside the DB.
        db=await _control(req,telegram_id,"status")
        if (db.get("ok") is not True or db.get("public_key")!=WALLET
                or str(db.get("wallet_id"))!=plan["wallet_id"] or _is_active(db.get("request"))):
            return _bulk_state(plan,"blocked",error="rent_bulk_wallet_or_pending_changed")
        items=plan["batches"][index]
        # Recheck this exact set of accounts, never perform another full wallet
        # scan inside the loop. No newly empty account enters the approval.
        for item,account in zip(items,await _accounts(items)):
            _verified_account(item,account,burn=False)
        quote,bundle=await _quote_batch(items,plan["wallet_id"])
        if not quote["canExecute"] or quote["feeLamports"]>plan["fee_cap"]:
            plan["blocked"]="rent_bulk_fee_or_reserve_changed"
            _save_plan(plan)
            return _bulk_state(plan,"blocked",error=plan["blocked"])
        request_id=str(uuid.uuid5(uuid.UUID(plan_id),f"batch:{index}:attempt:{plan['attempt']}"))
        plan["pending_id"]=request_id
        plan["started"]=True
        _save_plan(plan)  # Must be durable before the DB claim or signature.
        result=await _execute_close_bundle(telegram_id,req,request_id,quote,bundle)
        request=result.get("request")
        if request and request.get("requestId")==request_id:
            if request.get("status")=="confirmed":
                return _advance_bulk(plan,request)
            if request.get("status") in ("claimed","signed"):
                return _bulk_state(plan,"pending",request=request,error="rent_confirmation_pending_do_not_resend")
        if _bulk_request_deferrable(request):
            # A failed/expired batch is deferred, not allowed to stall the
            # remainder of the approved plan. The next full inventory scan
            # re-evaluates it from current on-chain state.
            plan.setdefault("deferred", []).append({
                "batchIndex": plan["index"],
                "requestId": request_id,
                "accountCount": len(plan["batches"][plan["index"]]),
                "reason": request.get("error"),
            })
            plan["last"] = request
            plan["pending_id"] = None
            plan["attempt"] = 0
            plan["index"] += 1
            plan["blocked"] = None
            _save_plan(plan)
            return _bulk_state(
                plan, "complete" if plan["index"] == len(plan["batches"]) else "running",
                request=request,
            )
        plan["blocked"]="rent_bulk_batch_not_confirmed"
        _save_plan(plan)
        return _bulk_state(plan,"blocked",request=request,error=plan["blocked"])
