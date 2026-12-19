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
import uuid
from datetime import datetime, timezone

from solders.hash import Hash
from solders.keypair import Keypair
from solders.message import Message
from solders.pubkey import Pubkey
from solders.transaction import Transaction

from sniper_rent_reclaim import (
    WALLET, MAX_BATCH, MAX_FEE, ReclaimRejected, _accounts, _instructions,
    _verified_account,
)
from sniper_wallet_withdrawal import _rpc, TOKEN_PROGRAM, TOKEN_2022_PROGRAM
from sniper_wallet_reconciliation import wallet_transaction_delta

log = logging.getLogger("zombcash.wallet_rent")
CONTROL = "rpc/sniper_wallet_rent_control"
RESERVE_LAMPORTS = 5_000_000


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
    return {
        "requestId": str(row["request_id"]),
        "status": row.get("status"),
        "signature": row.get("signature"),
        "accounts": len(row.get("items") or []),
        "feeLamports": row.get("fee_lamports"),
        "netLamports": row.get("net_lamports"),
        "error": row.get("error_code"),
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
    """Only empty, canonical ATA accounts with a closed trading position."""
    found = {}
    for result in results:
        values = result.get("value") if isinstance(result, dict) else None
        if not isinstance(values, list):
            raise ReclaimRejected("token_account_snapshot_unavailable")
        for row in values:
            try:
                account = row["account"]
                info = account["data"]["parsed"]["info"]
                mint = info["mint"]
                if mint not in eligible or info["tokenAmount"]["amount"] != "0":
                    continue
                item = {"address": row["pubkey"], "mint": mint,
                        "program": account["owner"], "amount": "0",
                        "decimals": info["tokenAmount"]["decimals"], "rent": account["lamports"]}
                _verified_account(item, account, burn=False)
                if mint in found and found[mint]["address"] != item["address"]:
                    # Multiple programs / unexpected duplicate mint: do not close.
                    found[mint] = None
                elif mint not in found:
                    found[mint] = item
            except (KeyError, TypeError, ValueError, ReclaimRejected, AttributeError):
                continue
    return sorted((item for item in found.values() if item),
                  key=lambda item: (-item["rent"], item["mint"], item["address"]))


def _preview_hash(items, fee):
    return hashlib.sha256(json.dumps({"wallet": WALLET, "items": items, "fee": fee},
                                     sort_keys=True, separators=(",", ":")).encode()).hexdigest()


async def _build_close_preview(telegram_id, req):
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
    results = await asyncio.gather(*[
        _rpc("getTokenAccountsByOwner", [WALLET, {"programId": program},
             {"encoding": "jsonParsed", "commitment": "confirmed"}])
        for program in (TOKEN_PROGRAM, TOKEN_2022_PROGRAM)
    ])
    all_items = _safe_items(results, set(eligible))
    items = all_items[:MAX_BATCH]
    total = sum(item["rent"] for item in all_items)
    if not items:
        return {"ok": True, "wallet": WALLET, "accounts": 0, "totalAccounts": 0,
                "grossLamports": 0, "totalGrossLamports": 0, "feeLamports": 0,
                "netLamports": 0, "canExecute": False, "request": _public_status(db.get("request"))}, None
    recent = await _rpc("getLatestBlockhash", [{"commitment": "confirmed"}])
    blockhash = Hash.from_string(recent["value"]["blockhash"])
    last_valid_height = recent["value"].get("lastValidBlockHeight")
    if type(last_valid_height) is not int or last_valid_height <= 0:
        raise ReclaimRejected("rent_blockhash_expiry_unavailable")
    instructions = _instructions(items, burn=False)
    message = Message.new_with_blockhash(instructions, Pubkey.from_string(WALLET), blockhash)
    quote = await _rpc("getFeeForMessage", [base64.b64encode(bytes(message)).decode("ascii"),
                                          {"commitment": "confirmed"}])
    fee = quote.get("value") if isinstance(quote, dict) else None
    gross = sum(item["rent"] for item in items)
    if type(fee) is not int or not 0 < fee <= MAX_FEE or gross <= fee:
        raise ReclaimRejected("rent_fee_quote_unavailable_or_not_profitable")
    balance = await _rpc("getBalance", [WALLET, {"commitment": "confirmed"}])
    available = isinstance(balance, dict) and type(balance.get("value")) is int and balance["value"] >= fee + RESERVE_LAMPORTS
    response = {"ok": True, "wallet": WALLET, "accounts": len(items), "totalAccounts": len(all_items),
                "grossLamports": gross, "totalGrossLamports": total, "feeLamports": fee,
                "netLamports": gross-fee, "canExecute": bool(available),
                "reason": None if available else "fee_reserve_unavailable",
                "previewId": _preview_hash(items, fee),
                "request": _public_status(db.get("request"))}
    return response, (items, blockhash, instructions, db["wallet_id"], last_valid_height)


async def rent_preview(telegram_id, req):
    response, _ = await _build_close_preview(telegram_id, req)
    return response


async def _reconcile(telegram_id, req, row):
    sig = row.get("signature")
    if row.get("status") != "signed" or not isinstance(sig, str) or not sig:
        return _public_status(row)
    request_id = row["request_id"]
    result = await _rpc("getSignatureStatuses", [[sig], {"searchTransactionHistory": True}])
    values = result.get("value") if isinstance(result, dict) else None
    status = values[0] if isinstance(values, list) and values else None
    if status is None:
        # Never infer expiry from a timeout. Require expiry on-chain, both
        # history lookups absent, unchanged accounts, and the DB age guard.
        try:
            age = (datetime.now(timezone.utc)-datetime.fromisoformat(str(row["updated_at"]).replace("Z", "+00:00"))).total_seconds()
            last_height = row.get("last_valid_block_height")
            if age >= 1200 and type(last_height) is int:
                height = await _rpc("getBlockHeight", [{"commitment": "confirmed"}])
                if type(height) is int and height > last_height:
                    probe = await _rpc("getTransaction", [sig, {"encoding": "json", "commitment": "confirmed",
                                                               "maxSupportedTransactionVersion": 0}])
                    if probe is None:
                        for item, account in zip(row["items"], await _accounts(row["items"])):
                            _verified_account(item, account, burn=False)
                        released = await _control(req, telegram_id, "abandon_expired", request_id=request_id,
                                                  signature=sig, block_height=height)
                        if released.get("ok") is True:
                            return _public_status({**row, "status": "skipped", "error_code": "expired_signature_absent_accounts_unchanged"})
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
    transaction = await _rpc("getTransaction", [sig, {"encoding": "json", "commitment": "confirmed",
                                                    "maxSupportedTransactionVersion": 0}])
    if not isinstance(transaction, dict) or type(transaction.get("slot")) is not int:
        return _public_status(row)
    delta = wallet_transaction_delta(transaction, WALLET, sig, transaction["slot"])
    gross = sum(int(item["rent"]) for item in row["items"])
    if (delta.failed or delta.delta_lamports <= 0 or delta.fee_lamports != int(row["fee_lamports"])
            or delta.delta_lamports + delta.fee_lamports != gross):
        log.warning("Manual rent wallet delta mismatch; signed request remains protected")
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
    db = await _control(req, telegram_id, "status")
    row = db.get("request")
    try:
        status = await _reconcile(telegram_id, req, row) if isinstance(row, dict) else None
    except Exception:
        status = _public_status(row)
    return {"ok": True, "request": status}


async def rent_execute(telegram_id, body, req):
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
        sim = await _rpc("simulateTransaction", [encoded, {"encoding": "base64", "sigVerify": True,
                                                           "commitment": "confirmed"}])
        sim_value = sim.get("value") if isinstance(sim, dict) else None
        if not isinstance(sim_value, dict) or sim_value.get("err") is not None:
            raise ReclaimRejected("rent_simulation_failed")
        # Durable, acknowledged state is mandatory BEFORE the only allowed send.
        mark = await _control(req, telegram_id, "sign", request_id=request_id, signature=signature, block_height=last_valid_height)
        if mark.get("ok") is not True:
            raise ReclaimRejected("rent_ledger_changed_before_broadcast")
        signed = True
        row = {**claim, "status": "signed", "signature": signature, "last_valid_block_height": last_valid_height}
        try:
            await _rpc("sendTransaction", [encoded, {"encoding": "base64", "preflightCommitment": "confirmed",
                                                     "maxRetries": 2}], timeout_seconds=20)
        except Exception:
            log.info("Manual rent broadcast uncertain; stored signature retained")
        for attempt in range(4):
            try:
                result = await _reconcile(telegram_id, req, row)
                if result and result.get("status") != "signed":
                    return {"ok": result.get("status") == "confirmed", "request": result}
            except Exception:
                break
            if attempt < 3:
                await asyncio.sleep(1)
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
