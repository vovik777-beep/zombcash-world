"""User-initiated, guarded SPL-token burn for parked managed-wallet positions.

A burn is deliberately fail-closed: it is possible only for a current parked
position with a confirmed non-zero chain balance, after the live SELL preflight
proves that no safe sell chunk exists. Unknown market-route outcomes require a separate explicit user acknowledgement.
Unknown chain-state or simulation outcomes never authorize burning.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import uuid
import time
from datetime import datetime, timezone
from aiohttp import ClientSession, ClientTimeout
from decimal import Decimal, InvalidOperation
from typing import Any

from solders.hash import Hash
from solders.instruction import AccountMeta, Instruction
from solders.keypair import Keypair
from solders.message import Message
from solders.pubkey import Pubkey
from solders.transaction import Transaction

from sniper_wallet_withdrawal import (
    SIGNATURE_RE,
    TOKEN_2022_PROGRAM,
    TOKEN_PROGRAM,
    WithdrawalError,
    _account_meta,
    _token_accounts_result,
)

PUBKEY_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
ACTIVE_STATUSES = {"prepared", "broadcasting", "submitted", "unknown"}

# Asset-preservation policy: positive token balances must remain parked.
# Irreversible BURN is disabled until an explicit, audited recovery policy is approved.
BURN_ENABLED = False
BURN_DISABLED_CODE = "nonzero_token_burn_disabled_asset_preservation_policy"


async def _rpc(method: str, params: list, *, timeout_seconds: int = 12) -> Any:
    """Use the shared resilient Solana RPC pool for BURN reads and exact-byte relay.

    Reads use the execution layer's read-only provider failover. Broadcasts use
    its same-signed-bytes relay and preserve ambiguous outcomes as unknown.
    """
    from sniper_execution import _solana_rpc_call, _send_signed_rpc
    if method != "sendTransaction":
        try:
            return await asyncio.wait_for(_solana_rpc_call(method, params), timeout=timeout_seconds)
        except Exception as exc:
            raise WithdrawalError("solana_rpc_" + method.lower() + "_unavailable") from exc

    if not isinstance(params, list) or not params or not isinstance(params[0], str):
        raise WithdrawalError("solana_rpc_sendtransaction_invalid_payload")
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    try:
        from solders.transaction import VersionedTransaction
        transaction = VersionedTransaction.from_bytes(base64.b64decode(params[0], validate=True))
        if not transaction.signatures:
            raise ValueError("missing_signature")
        signature = str(transaction.signatures[0])
        timeout = ClientTimeout(total=timeout_seconds, connect=4)
        async with ClientSession(timeout=timeout) as session:
            status, body, provider = await _send_signed_rpc(session, payload, signature)
        if status == 200 and isinstance(body, dict) and body.get("result") == signature:
            return signature
        raise WithdrawalError("solana_rpc_sendtransaction_outcome_unknown")
    except WithdrawalError:
        raise
    except Exception as exc:
        raise WithdrawalError("solana_rpc_sendtransaction_unavailable") from exc


class BurnError(RuntimeError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _token_amount(raw: int, decimals: int) -> str:
    value = Decimal(raw) / (Decimal(10) ** decimals)
    return format(value, "f")


def _burn_plan(accounts, token_result, owner: str, mint: str, program_id: str,
               amount_raw: int, reclaim_rent: bool) -> list[dict]:
    """Build a deterministic exact-quantity manifest; never close a nonempty source."""
    values = token_result.get("value", []) if isinstance(token_result, dict) else []
    details = {}
    for row in values if isinstance(values, list) else []:
        try:
            account = row["account"]
            info = account["data"]["parsed"]["info"]
            address = str(row["pubkey"])
            if address in details:
                raise BurnError("duplicate_token_account_in_burn_snapshot")
            details[address] = (account, info)
        except (KeyError, TypeError):
            continue
    plan = []
    remaining = amount_raw
    for account in sorted(accounts, key=lambda item: str(item["address"])):
        if remaining <= 0:
            break
        address = str(account["address"])
        chain_account, info = details.get(address, ({}, {}))
        if (info.get("state") != "initialized" or info.get("owner") != owner
                or info.get("mint") != mint or chain_account.get("owner") != program_id):
            raise BurnError("token_account_not_initialized_or_frozen")
        raw = int(account["amount"])
        part = min(raw, remaining)
        if part <= 0:
            continue
        lamports = chain_account.get("lamports")
        # Native wrapped SOL and other close authorities are never closed.
        # Token-2022 accounts may have additional close restrictions; the full
        # atomic instruction list must pass simulation, with no burn-only fallback.
        close = (reclaim_rent and part == raw and info.get("isNative") is False
                 and info.get("closeAuthority") in (None, owner)
                 and type(lamports) is int and lamports > 0)
        plan.append({"address": address, "amount": part, "close": close,
                     "rent": lamports if close else 0})
        remaining -= part
        if len(plan) > 8:
            raise BurnError("too_many_token_accounts_for_safe_burn")
    if remaining != 0 or not plan:
        raise BurnError("confirmed_token_balance_changed_during_burn_preparation")
    return plan


def _rent_quote(owner: str, mint: str, program_id: str, decimals: int, plan: list[dict], fee: int) -> dict:
    gross = sum(item["rent"] for item in plan)
    closes = sum(1 for item in plan if item["close"])
    identity = {"owner": owner, "mint": mint, "program": program_id,
                "decimals": decimals, "plan": plan, "fee": fee}
    return {"rentReclaimSupported": True, "rentQuoteId": hashlib.sha256(
                json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest(), "rentLamports": gross, "closeAccounts": closes,
            "netRentLamports": gross - fee}


async def _verified_rent_receipt(signature: str, owner: str, plan: list[dict], quote: dict) -> dict:
    """Do not call a quoted return received until transaction metadata proves it."""
    base = {"quotedRentLamports": quote["rentLamports"],
            "closedAccounts": quote["closeAccounts"], "rentRefundVerified": False}
    try:
        tx = await asyncio.wait_for(_rpc("getTransaction", [signature, {
            "encoding": "json", "commitment": "confirmed", "maxSupportedTransactionVersion": 0
        }]), timeout=4)
        meta, wire = tx["meta"], tx["transaction"]
        if meta.get("err") is not None or signature not in wire["signatures"]:
            return base
        keys = wire["message"]["accountKeys"]
        pre, post, fee = meta["preBalances"], meta["postBalances"], meta["fee"]
        if (not isinstance(keys, list) or len(keys) != len(pre) or len(pre) != len(post)
                or type(fee) is not int or fee < 0 or keys[0] != owner):
            return base
        gross = 0
        for item in plan:
            if item["close"]:
                index = keys.index(item["address"])
                if type(pre[index]) is not int or pre[index] < 0 or post[index] != 0:
                    return base
                gross += pre[index]
        if type(pre[0]) is not int or type(post[0]) is not int or post[0] - pre[0] != gross - fee:
            return base
        return {**base, "rentRefundVerified": True, "rentRefundLamports": gross,
                "netRefundLamports": gross - fee, "feeLamports": fee}
    except Exception:
        return base


async def _build_signed_burn(
    public_key: str,
    secret: str | None,
    mint: str,
    position_quantity: Decimal,
    reclaim_rent: bool = False,
) -> tuple[bytes, str, int, int, int, dict, list[dict]]:
    try:
        keypair = Keypair.from_base58_string(secret) if secret is not None else None
        owner = Pubkey.from_string(public_key)
        mint_key = Pubkey.from_string(mint)
    except Exception as exc:
        raise BurnError("managed_wallet_key_or_mint_invalid") from exc
    if keypair is not None and str(keypair.pubkey()) != public_key:
        raise BurnError("managed_wallet_key_mismatch")

    try:
        token_result = await _rpc(
            "getTokenAccountsByOwner",
            [public_key, {"mint": mint}, {"encoding": "jsonParsed", "commitment": "confirmed"}],
        )
        accounts, chain_raw, decimals, program_id = _token_accounts_result(token_result, public_key, mint)
    except WithdrawalError as exc:
        raise BurnError(exc.code) from exc

    if chain_raw <= 0 or not accounts:
        raise BurnError("confirmed_token_balance_empty")
    if program_id not in {TOKEN_PROGRAM, TOKEN_2022_PROGRAM}:
        raise BurnError("unsupported_token_program")

    scaled_quantity = position_quantity * (Decimal(10) ** decimals)
    if scaled_quantity != scaled_quantity.to_integral_value():
        raise BurnError("parked_position_quantity_exceeds_token_precision")
    ledger_raw = int(scaled_quantity)
    if ledger_raw <= 0:
        raise BurnError("parked_position_has_no_confirmed_burnable_balance")
    if chain_raw < ledger_raw:
        raise BurnError("confirmed_balance_below_tracked_parked_quantity")
    # Burn exactly the tracked parked quantity, never a partial amount and
    # never any untracked surplus in the wallet.
    amount_raw = ledger_raw

    plan = _burn_plan(accounts, token_result, public_key, mint, program_id, amount_raw, reclaim_rent)
    token_program = Pubkey.from_string(program_id)
    instructions: list[Instruction] = []
    for item in plan:
        address = Pubkey.from_string(item["address"])
        part = item["amount"]
        # BurnChecked (15) burns only the tracked portion of the source.
        instructions.append(Instruction(
            token_program,
            bytes([15]) + int(part).to_bytes(8, "little") + bytes([decimals]),
            [_account_meta(address, False, True), _account_meta(mint_key, False, True),
             _account_meta(owner, True, False)],
        ))
        if item["close"]:
            # CloseAccount (9) follows BurnChecked in the SAME transaction.
            # The token program enforces zero balance and close authority.
            # The only refund destination is the managed wallet itself.
            instructions.append(Instruction(
                token_program, bytes([9]),
                [_account_meta(address, False, True), _account_meta(owner, False, True),
                 _account_meta(owner, True, False)],
            ))

    latest = await _rpc("getLatestBlockhash", [{"commitment": "confirmed"}])
    blockhash_text = (((latest or {}).get("value") or {}).get("blockhash"))
    if not isinstance(blockhash_text, str):
        raise BurnError("latest_blockhash_unavailable")
    blockhash = Hash.from_string(blockhash_text)
    transaction = Transaction.new_unsigned(Message.new_with_blockhash(instructions, owner, blockhash))
    raw = bytes(transaction)
    if len(raw) > 1232:
        raise BurnError("burn_transaction_too_large")

    fee_result = await _rpc("getFeeForMessage", [
        base64.b64encode(bytes(transaction.message)).decode("ascii"),
        {"commitment": "confirmed"},
    ])
    fee_lamports = fee_result.get("value") if isinstance(fee_result, dict) else None
    if not isinstance(fee_lamports, int) or isinstance(fee_lamports, bool) or fee_lamports < 0:
        raise BurnError("burn_fee_quote_unavailable")
    balance_result = await _rpc("getBalance", [public_key, {"commitment": "confirmed"}])
    source_lamports = balance_result.get("value") if isinstance(balance_result, dict) else None
    if not isinstance(source_lamports, int) or source_lamports < fee_lamports + 5_000_000:
        raise BurnError("insufficient_sol_for_burn_fee_and_reserve")

    simulation = await _rpc("simulateTransaction", [
        base64.b64encode(raw).decode("ascii"),
        {"encoding": "base64", "sigVerify": False, "commitment": "confirmed"},
    ])
    sim_value = simulation.get("value") if isinstance(simulation, dict) else None
    if not isinstance(sim_value, dict) or sim_value.get("err") is not None:
        raise BurnError("burn_and_close_simulation_failed" if reclaim_rent else "burn_simulation_failed")

    quote = _rent_quote(public_key, mint, program_id, decimals, plan, fee_lamports) if reclaim_rent else {}
    signature = ""
    if keypair is not None:
        transaction.sign([keypair], blockhash)
        raw = bytes(transaction)
        signature = str(transaction.signatures[0]) if transaction.signatures else ""
        if not SIGNATURE_RE.fullmatch(signature):
            raise BurnError("burn_signature_invalid")
    return raw, signature, amount_raw, decimals, fee_lamports, quote, plan


async def _preflight_no_safe_sell(telegram_id: int, mint: str, amount: Decimal, supabase_request) -> None:
    try:
        from sniper_execution import check_execution_rpc, simulate_pumpportal_sell
        from sniper_live_engine import _prepare_safe_live_sell_chunk
    except Exception as exc:
        raise BurnError("sell_route_check_unavailable") from exc

    try:
        if not await check_execution_rpc():
            raise BurnError("sell_route_check_rpc_unavailable")
        await asyncio.wait_for(_prepare_safe_live_sell_chunk(
            supabase_request,
            telegram_id=int(telegram_id),
            mint=mint,
            remaining=amount,
            simulator=simulate_pumpportal_sell,
            require_conclusive_routes=True,
            bypass_preflight_cooldown=True,
            prefer_jupiter=True, manual_probe=True,
        ), timeout=23)
    except BurnError:
        raise
    except asyncio.TimeoutError as exc:
        raise BurnError("sell_route_check_inconclusive:manual:timeout") from exc
    except RuntimeError as exc:
        if str(exc) == "live_sell_no_safe_chunk":
            return
        message = str(exc)
        if message.startswith("live_sell_route_check_inconclusive:"):
            detail = message.split(":", 1)[1]
            safe_detail = re.sub(r"[^a-z0-9_,:.-]", "", detail.lower())[:240]
            raise BurnError("sell_route_check_inconclusive:" + safe_detail) from exc
        raise BurnError("sell_route_check_inconclusive") from exc
    except Exception as exc:
        raise BurnError("sell_route_check_inconclusive") from exc

    # A safe sell chunk was returned. Burning is forbidden.
    raise BurnError("safe_sell_route_available")


_BURN_HISTORY_RECHECK = {}


async def _old_burn_expiry_proven(row: dict, telegram_id: int, supabase_request) -> bool:
    """Recent-blockhash burn: never unlock on age or a null RPC response alone."""
    try:
        created = datetime.fromisoformat(str(row["created_at"]).replace("Z", "+00:00"))
        if created.tzinfo is None:
            return False
        if (datetime.now(timezone.utc) - created).total_seconds() < 900:
            return False
        sig, mint = str(row["signature"]), str(row["mint"])
        raw = int(row["amount_raw"])
        if not SIGNATURE_RE.fullmatch(sig) or not PUBKEY_RE.fullmatch(mint) or raw <= 0:
            return False
        request_id = str(row["request_id"])
        now = time.monotonic()
        if now - _BURN_HISTORY_RECHECK.get(request_id, -1000) < 300:
            return False
        if len(_BURN_HISTORY_RECHECK) > 500:
            _BURN_HISTORY_RECHECK.clear()
        _BURN_HISTORY_RECHECK[request_id] = now
        wallet = await supabase_request("POST","rpc/sniper_wallet_get",payload={"p_telegram_id":telegram_id})
        owner = str(wallet["publicKey"])
        if not PUBKEY_RE.fullmatch(owner):
            return False
        cutoff = int(created.timestamp()) - 180
        async with ClientSession(timeout=ClientTimeout(total=6,connect=2)) as session:
            async def public_rpc(method, params):
                async with session.post("https://api.mainnet-beta.solana.com",json={
                    "jsonrpc":"2.0","id":1,"method":method,"params":params
                }) as response:
                    body = await response.json(content_type=None)
                    if response.status != 200 or not isinstance(body,dict) or body.get("error") or "result" not in body:
                        raise BurnError("burn_history_rpc_unavailable")
                    return body["result"]
            async def verify(rpc):
                status = await rpc("getSignatureStatuses",[[sig],{"searchTransactionHistory":True}])
                if not isinstance(status,dict) or status.get("value") != [None]:
                    return False
                tx = await rpc("getTransaction",[sig,{"encoding":"json","commitment":"finalized","maxSupportedTransactionVersion":0}])
                if tx is not None:
                    return False
                result = await rpc("getTokenAccountsByOwner",[owner,{"mint":mint},{"encoding":"jsonParsed","commitment":"finalized"}])
                _, balance, decimals, _ = _token_accounts_result(result,owner,mint)
                if balance != raw or decimals != int(row["decimals"]):
                    return False
                before = None
                for _ in range(4):
                    opts={"limit":1000,"commitment":"finalized"}
                    if before: opts["before"]=before
                    history=await rpc("getSignaturesForAddress",[owner,opts])
                    if not isinstance(history,list) or not history:
                        return False
                    if any(not isinstance(item,dict) or not item.get("signature") or item["signature"]==sig for item in history):
                        return False
                    if any(isinstance(item.get("blockTime"),int) and item["blockTime"]<cutoff for item in history):
                        return True
                    before=history[-1]["signature"]
                return False
            # Helius and public Solana are separate providers. Both must
            # positively cover the historical interval and agree on balance.
            results = await asyncio.wait_for(asyncio.gather(verify(_rpc),verify(public_rpc),return_exceptions=True),timeout=13)
            return all(result is True for result in results)
    except Exception:
        return False


async def reconcile_burn_status(telegram_id: int, supabase_request) -> list[dict[str, Any]]:
    """Resolve known signatures before exposing parked positions to the UI."""
    rows = await supabase_request(
        "POST", "rpc/sniper_wallet_burn_status",
        payload={"p_telegram_id": int(telegram_id)},
    )
    if not isinstance(rows, list):
        raise BurnError("burn_status_response_invalid")

    now_rows: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        request_id = str(row.get("request_id") or "")
        status = str(row.get("status") or "")
        signature = str(row.get("signature") or "")
        if status == "prepared" and not signature:
            # No signature means sendTransaction could not have been called.
            try:
                created = row.get("created_at")
                from datetime import datetime, timezone
                age = (datetime.now(timezone.utc) - datetime.fromisoformat(str(created).replace("Z", "+00:00"))).total_seconds()
            except Exception:
                age = 0
            if age >= 120:
                await supabase_request(
                    "POST", "rpc/sniper_wallet_burn_update",
                    payload={"p_request_id": request_id, "p_status": "failed",
                             "p_signature": None, "p_error_code": "prepared_burn_expired_before_broadcast"},
                )
                continue
        elif signature and status in {"broadcasting", "submitted", "unknown"}:
            try:
                from sniper_execution import fetch_signature_status, fetch_confirmed_transaction
                entry = await fetch_signature_status(signature)
                # A provider may omit historical signature status even when a confirmed
                # transaction is available. Verify that exact signature through getTransaction.
                if entry is None:
                    tx = await fetch_confirmed_transaction(signature, attempts=1)
                    if isinstance(tx,dict) and isinstance(tx.get("meta"),dict) and "err" in tx["meta"] and signature in (tx.get("transaction") or {}).get("signatures",[]):
                        entry={"err":tx["meta"]["err"],"confirmationStatus":"confirmed"}
                    elif await _old_burn_expiry_proven(row,telegram_id,supabase_request):
                        await supabase_request("POST","rpc/sniper_wallet_burn_update",
                            payload={"p_request_id":request_id,"p_status":"failed","p_signature":signature,
                                     "p_error_code":"expired_verified_two_rpc_history_balance_unchanged"})
                        continue
                    else:
                        row=dict(row)
                        row["reconciliation_error"]="burn_signature_not_found_in_history"
                if isinstance(entry, dict) and entry.get("err") is not None:
                    await supabase_request(
                        "POST", "rpc/sniper_wallet_burn_update",
                        payload={"p_request_id": request_id, "p_status": "failed",
                                 "p_signature": signature, "p_error_code": "burn_transaction_failed_on_chain"},
                    )
                    continue
                if isinstance(entry, dict) and entry.get("confirmationStatus") in {"confirmed", "finalized"}:
                    await supabase_request(
                        "POST", "rpc/sniper_wallet_burn_finalize",
                        payload={"p_request_id": request_id, "p_signature": signature},
                    )
                    continue
            except Exception as exc:
                # A status lookup/finalization failure is not proof of failure; keep the lock.
                # Preserve an actionable diagnostic without exposing secrets or provider payloads.
                row = dict(row)
                row["reconciliation_error"] = "burn_reconciliation_" + type(exc).__name__.lower()
        now_rows.append(row)

    refreshed = await supabase_request(
        "POST", "rpc/sniper_wallet_burn_status",
        payload={"p_telegram_id": int(telegram_id)},
    )
    if not isinstance(refreshed, list):
        raise BurnError("burn_status_response_invalid")
    diagnostics = {str(row.get("request_id")): row.get("reconciliation_error") for row in now_rows if row.get("reconciliation_error")}
    for row in refreshed:
        if isinstance(row,dict) and str(row.get("request_id")) in diagnostics:
            row["reconciliation_error"] = diagnostics[str(row.get("request_id"))]
    return refreshed


async def _external_burn_target(telegram_id, body, supabase_request, wallet, *, proof=None):
    """No inferred positions; exact audited account and latest successful chain signature."""
    mint = str(body.get("mint") or "")
    if not PUBKEY_RE.fullmatch(mint) or mint in {"So11111111111111111111111111111111111111112", "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"}:
        raise BurnError("external_burn_mint_invalid")
    if proof is None:
        rows = await supabase_request("POST", "rpc/sniper_wallet_asset_origins", payload={
            "p_telegram_id": int(telegram_id), "p_wallet_id": wallet["walletId"], "p_mints": [mint]})
        proof = rows[0] if isinstance(rows, list) and len(rows) == 1 else None
    if (not isinstance(proof, dict) or proof.get("mint") != mint
            or proof.get("origin") != "external_transfer" or proof.get("burnPending") is not False):
        raise BurnError("external_burn_provenance_unavailable")
    try:
        expected = int(proof["evidenceRaw"])
        decimals = int(proof["evidenceDecimals"])
        account = str(proof["evidenceAccount"])
        head = str(proof["evidenceHead"])
        if not 0 < expected <= 2**64-1 or not 0 <= decimals <= 18 or not PUBKEY_RE.fullmatch(account) or not SIGNATURE_RE.fullmatch(head):
            raise ValueError("invalid proof")
        snapshot = await _rpc("getTokenAccountsByOwner", [str(wallet["publicKey"]), {"mint": mint}, {"encoding": "jsonParsed", "commitment": "confirmed"}])
        accounts, raw, chain_decimals, _program = _token_accounts_result(snapshot, str(wallet["publicKey"]), mint)
        if raw != expected or chain_decimals != decimals or len(accounts) != 1 or str(accounts[0]["address"]) != account:
            raise BurnError("external_burn_evidence_changed")
        history = await _rpc("getSignaturesForAddress", [account, {"limit": 10, "commitment": "confirmed"}])
        if not isinstance(history, list) or not all(isinstance(row, dict) and "err" in row for row in history):
            raise BurnError("external_burn_evidence_changed")
        latest = next((row.get("signature") for row in history if row["err"] is None), None)
        if latest != head:
            raise BurnError("external_burn_evidence_changed")
    except BurnError:
        raise
    except Exception as exc:
        raise BurnError("external_burn_evidence_unavailable") from exc
    return {"mint": mint, "quantity": str(Decimal(expected).scaleb(-decimals)), "_proof": proof}


async def handle_parked_burn(telegram_id: int, body: dict, supabase_request) -> dict:
    if not BURN_ENABLED:
        raise BurnError(BURN_DISABLED_CODE)
    if not isinstance(body, dict) or body.get("confirmation") not in {"BURN PARKED TOKEN","BURN EXTERNAL TOKEN"}:
        raise BurnError("explicit_parked_burn_confirmation_required")
    external = body.get("confirmation") == "BURN EXTERNAL TOKEN"
    if external and (body.get("assetOrigin") != "external_transfer" or body.get("positionId") or body.get("allowUnverifiedRoute") or body.get("reclaimRent") is not True):
        raise BurnError("explicit_external_burn_confirmation_required")
    if body.get("allowUnverifiedRoute") is True:
        raise BurnError("sell_route_check_inconclusive")
    allow_unknown = False
    reclaim_rent = body.get("reclaimRent") is True
    if (allow_unknown or reclaim_rent) and (body.get("expectedQuantity") is None or body.get("expectedFeeLamports") is None):
        raise BurnError("explicit_burn_quantity_and_fee_required")
    if reclaim_rent and (body.get("confirmRentReclaim") is not True or not isinstance(body.get("expectedRentQuote"), str)):
        raise BurnError("explicit_burn_refund_quote_required")
    try:
        request_id = str(uuid.UUID(str(body.get("requestId") or "")))
        position_id = "" if external else str(uuid.UUID(str(body.get("positionId") or "")))
    except Exception as exc:
        raise BurnError("parked_burn_request_or_position_id_invalid") from exc

    wallet = await supabase_request(
        "POST", "rpc/sniper_wallet_get",
        payload={"p_telegram_id": int(telegram_id)},
    )
    if (not isinstance(wallet, dict) or wallet.get("status") != "active"
            or wallet.get("custodyMode") != "managed" or not wallet.get("publicKey")
            or not wallet.get("walletId")):
        raise BurnError("active_managed_wallet_required")

    if external:
        positions = []
        position = await _external_burn_target(telegram_id, body, supabase_request, wallet)
    else:
        positions = await supabase_request(
            "POST", "rpc/sniper_live_parked_positions",
            payload={"p_telegram_id": int(telegram_id)},
        )
        if not isinstance(positions, list):
            raise BurnError("parked_position_state_unavailable")
        position = next((
            item for item in positions
            if isinstance(item, dict)
            and str(item.get("position_id") or "") == position_id
            and int(item.get("telegram_id") or 0) == int(telegram_id)
            and str(item.get("wallet_id") or "") == str(wallet["walletId"])
            and str(item.get("position_status") or "") == "parked"
        ), None)
        if not position:
            raise BurnError("current_parked_position_not_found")

    mint = str(position.get("mint") or "")
    if body.get("mint") is not None and str(body.get("mint")) != mint:
        raise BurnError("parked_burn_mint_mismatch")
    if any(isinstance(item, dict) and str(item.get("wallet_id") or "") == str(wallet["walletId"])
           and str(item.get("mint") or "") == mint
           and str(item.get("position_id") or "") != position_id
           and str(item.get("position_status") or "") in {"open", "parked", "closing"}
           for item in positions):
        raise BurnError("multiple_live_positions_for_mint")
    try:
        quantity = Decimal(str(position.get("quantity") or "0"))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise BurnError("parked_position_quantity_invalid") from exc
    if not PUBKEY_RE.fullmatch(mint) or not quantity.is_finite() or quantity <= 0:
        raise BurnError("parked_position_has_no_burnable_quantity")

    # The route check must be conclusive before an irreversible instruction is
    # built. Chain balance is read at confirmed commitment and capped by ledger
    # quantity, so untracked wallet surplus is never burned.
    from sniper_wallet_withdrawal import _token_accounts_result
    try:
        token_result = await _rpc(
            "getTokenAccountsByOwner",
            [str(wallet["publicKey"]), {"mint": mint}, {"encoding": "jsonParsed", "commitment": "confirmed"}],
        )
        accounts, chain_raw, decimals, _program_id = _token_accounts_result(
            token_result, str(wallet["publicKey"]), mint
        )
    except WithdrawalError as exc:
        raise BurnError(exc.code) from exc
    if chain_raw <= 0 or not accounts:
        raise BurnError("confirmed_token_balance_empty")
    scaled_quantity = quantity * (Decimal(10) ** decimals)
    if scaled_quantity != scaled_quantity.to_integral_value():
        raise BurnError("parked_position_quantity_exceeds_token_precision")
    ledger_raw = int(scaled_quantity)
    if ledger_raw <= 0:
        raise BurnError("parked_position_has_no_confirmed_burnable_balance")
    if chain_raw < ledger_raw:
        raise BurnError("confirmed_balance_below_tracked_parked_quantity")
    preflight_raw = ledger_raw
    if body.get("expectedQuantity") is not None and Decimal(str(body["expectedQuantity"])) != quantity:
        raise BurnError("confirmed_balance_changed_repeat_preflight")
    try:
        await _preflight_no_safe_sell(int(telegram_id), mint, Decimal(preflight_raw) / (Decimal(10) ** decimals), supabase_request)
    except BurnError as exc:
        if not allow_unknown or not exc.code.startswith("sell_route_check_inconclusive"):
            raise

    secret = await supabase_request(
        "POST", "rpc/sniper_wallet_secret",
        payload={"p_telegram_id": int(telegram_id)},
    )
    if not isinstance(secret, str) or not secret:
        raise BurnError("managed_wallet_secret_unavailable")

    raw, signature, amount_raw, decimals, fee_lamports, rent_quote, plan = await _build_signed_burn(
        str(wallet["publicKey"]), secret, mint, quantity, reclaim_rent=reclaim_rent
    )
    if amount_raw != preflight_raw:
        raise BurnError("confirmed_balance_changed_repeat_preflight")
    if not external and reclaim_rent and rent_quote.get("netRentLamports", 0) <= 0:
        raise BurnError("burn_no_positive_rent_reclaim")
    if body.get("expectedFeeLamports") is not None and str(body["expectedFeeLamports"]) != str(fee_lamports):
        raise BurnError("burn_fee_changed_repeat_preview")
    if reclaim_rent and body["expectedRentQuote"] != rent_quote["rentQuoteId"]:
        raise BurnError("burn_refund_changed_repeat_preview")
    if external:
        await _external_burn_target(telegram_id, body, supabase_request, wallet, proof=position["_proof"])
        if len(plan) != 1 or plan[0]["address"] != position["_proof"]["evidenceAccount"] or not plan[0]["close"] or rent_quote.get("netRentLamports", 0) <= 0:
            raise BurnError("external_burn_no_safe_rent_reclaim")
    claim = await supabase_request(
        "POST", "rpc/sniper_wallet_external_burn_claim" if external else "rpc/sniper_wallet_burn_claim",
        payload={
            "p_request_id": request_id,
            "p_telegram_id": int(telegram_id),
            "p_wallet_id": wallet["walletId"],
            **({"p_evidence_head": position["_proof"]["evidenceHead"]} if external else {"p_position_id": position_id}),
            "p_mint": mint,
            "p_amount_raw": str(amount_raw),
            "p_decimals": decimals,
        },
    )
    if not isinstance(claim, dict):
        raise BurnError("parked_burn_claim_invalid")

    if (str(claim.get("wallet_id") or "") != str(wallet["walletId"])
            or str(claim.get("position_id") or "") != position_id
            or str(claim.get("mint") or "") != mint
            or str(claim.get("telegram_id") or "") != str(telegram_id)):
        raise BurnError("parked_burn_claim_identity_mismatch")

    if claim.get("claimed") is not True:
        same_request = str(claim.get("request_id") or "") == request_id
        return {
            "ok": claim.get("status") == "confirmed",
            "status": str(claim.get("status") or "unknown"),
            "requestId": claim.get("request_id") or request_id,
            "positionId": claim.get("position_id"),
            "signature": claim.get("signature"),
            "note": "An existing or concurrent burn owns this parked mint; no duplicate transaction was broadcast.",
            "sameRequest": same_request,
        }

    await supabase_request(
        "POST", "rpc/sniper_wallet_burn_update",
        payload={"p_request_id": request_id, "p_status": "broadcasting",
                 "p_signature": signature, "p_error_code": None},
    )
    try:
        result = await _rpc("sendTransaction", [
            base64.b64encode(raw).decode("ascii"),
            {"encoding": "base64", "preflightCommitment": "confirmed", "maxRetries": 3},
        ], timeout_seconds=20)
        if result != signature:
            await supabase_request(
                "POST", "rpc/sniper_wallet_burn_update",
                payload={"p_request_id": request_id, "p_status": "unknown",
                         "p_signature": signature, "p_error_code": "broadcast_signature_mismatch"},
            )
            return {"ok": False, "status": "unknown", "requestId": request_id, "signature": signature}
    except WithdrawalError as exc:
        await supabase_request(
            "POST", "rpc/sniper_wallet_burn_update",
            payload={"p_request_id": request_id, "p_status": "unknown",
                     "p_signature": signature, "p_error_code": exc.code},
        )
        return {
            "ok": False, "status": "unknown", "requestId": request_id, "signature": signature,
            "note": "Broadcast outcome is uncertain. Do not retry; wait for chain reconciliation.",
        }

    await supabase_request(
        "POST", "rpc/sniper_wallet_burn_update",
        payload={"p_request_id": request_id, "p_status": "submitted",
                 "p_signature": signature, "p_error_code": None},
    )
    for _ in range(8):
        try:
            status_result = await _rpc(
                "getSignatureStatuses", [[signature], {"searchTransactionHistory": True}]
            )
            values = status_result.get("value") if isinstance(status_result, dict) else None
            entry = values[0] if isinstance(values, list) and values else None
            if isinstance(entry, dict):
                if entry.get("err") is not None:
                    await supabase_request(
                        "POST", "rpc/sniper_wallet_burn_update",
                        payload={"p_request_id": request_id, "p_status": "failed",
                                 "p_signature": signature, "p_error_code": "burn_transaction_failed_on_chain"},
                    )
                    return {"ok": False, "status": "failed", "requestId": request_id, "signature": signature}
                if entry.get("confirmationStatus") in {"confirmed", "finalized"}:
                    finalized = await supabase_request(
                        "POST", "rpc/sniper_wallet_burn_finalize",
                        payload={"p_request_id": request_id, "p_signature": signature},
                    )
                    if (not isinstance(finalized, dict) or finalized.get("status") != "confirmed"
                            or str(finalized.get("request_id")) != request_id
                            or str(finalized.get("position_id") or "") != position_id
                            or finalized.get("signature") != signature):
                        # A chain confirmation is not proof of successful ledger finalization.
                        return {"ok": False, "status": "confirmed_pending_reconciliation",
                                "requestId": request_id, "positionId": position_id, "signature": signature}
                    receipt = await _verified_rent_receipt(signature, str(wallet["publicKey"]), plan, rent_quote) if reclaim_rent else {}
                    return {
                        **receipt,
                        "ok": True, "status": "confirmed", "requestId": request_id,
                        "positionId": position_id, "mint": mint,
                        "burnedAmount": _token_amount(amount_raw, decimals),
                        "feeLamports": fee_lamports, "signature": signature,
                        "finalized": isinstance(finalized, dict),
                    }
        except Exception:
            pass
        await asyncio.sleep(0.75)

    return {
        "ok": False, "status": "submitted", "requestId": request_id,
        "positionId": position_id, "mint": mint,
        "burnedAmount": _token_amount(amount_raw, decimals),
        "feeLamports": fee_lamports, "signature": signature,
        "note": "Transaction submitted but not yet confirmed. Do not retry; refresh the wallet for reconciliation.",
    }


async def handle_parked_burn_preflight(telegram_id: int, body: dict, supabase_request) -> dict:
    """Read-only readiness check. Never claims a burn row or broadcasts a transaction."""
    if not BURN_ENABLED:
        raise BurnError(BURN_DISABLED_CODE)
    if not isinstance(body, dict):
        raise BurnError("parked_burn_preflight_request_invalid")
    external = body.get("assetOrigin") == "external_transfer"
    if external and (body.get("positionId") or body.get("allowUnverifiedRoute") or body.get("reclaimRent") is not True):
        raise BurnError("external_burn_preflight_invalid")
    try:
        position_id = "" if external else str(uuid.UUID(str(body.get("positionId") or "")))
    except Exception as exc:
        raise BurnError("parked_burn_preflight_position_id_invalid") from exc

    wallet = await supabase_request("POST", "rpc/sniper_wallet_get", payload={"p_telegram_id": int(telegram_id)})
    if (not isinstance(wallet, dict) or wallet.get("status") != "active"
            or wallet.get("custodyMode") != "managed" or not wallet.get("publicKey") or not wallet.get("walletId")):
        raise BurnError("active_managed_wallet_required")

    if external:
        positions = []
        position = await _external_burn_target(telegram_id, body, supabase_request, wallet)
    else:
        positions = await supabase_request("POST", "rpc/sniper_live_parked_positions", payload={"p_telegram_id": int(telegram_id)})
        if not isinstance(positions, list):
            raise BurnError("parked_position_state_unavailable")
        position = next((item for item in positions if isinstance(item, dict)
            and str(item.get("position_id") or "") == position_id
            and int(item.get("telegram_id") or 0) == int(telegram_id)
            and str(item.get("wallet_id") or "") == str(wallet["walletId"])
            and str(item.get("position_status") or "") == "parked"), None)
        if not position:
            raise BurnError("current_parked_position_not_found")
    mint = str(position.get("mint") or "")
    if body.get("mint") is not None and str(body.get("mint")) != mint:
        raise BurnError("parked_burn_mint_mismatch")
    if any(isinstance(item, dict) and str(item.get("wallet_id") or "") == str(wallet["walletId"])
           and str(item.get("mint") or "") == mint
           and str(item.get("position_id") or "") != position_id
           and str(item.get("position_status") or "") in {"open", "parked", "closing"}
           for item in positions):
        raise BurnError("multiple_live_positions_for_mint")
    try:
        quantity = Decimal(str(position.get("quantity") or "0"))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise BurnError("parked_position_quantity_invalid") from exc
    if not PUBKEY_RE.fullmatch(mint) or not quantity.is_finite() or quantity <= 0:
        raise BurnError("parked_position_has_no_burnable_quantity")

    try:
        token_result = await _rpc("getTokenAccountsByOwner", [str(wallet["publicKey"]), {"mint": mint}, {"encoding": "jsonParsed", "commitment": "confirmed"}])
        accounts, chain_raw, decimals, program_id = _token_accounts_result(token_result, str(wallet["publicKey"]), mint)
    except WithdrawalError as exc:
        raise BurnError(exc.code) from exc
    if chain_raw <= 0 or not accounts:
        raise BurnError("confirmed_token_balance_empty")
    scaled = quantity * (Decimal(10) ** decimals)
    if scaled != scaled.to_integral_value():
        raise BurnError("parked_position_quantity_exceeds_token_precision")
    ledger_raw = int(scaled)
    if ledger_raw <= 0:
        raise BurnError("parked_position_has_no_confirmed_burnable_balance")
    if chain_raw < ledger_raw:
        raise BurnError("confirmed_balance_below_tracked_parked_quantity")

    route_warning = None
    try:
        await _preflight_no_safe_sell(int(telegram_id), mint, quantity, supabase_request)
    except BurnError as exc:
        if exc.code == "safe_sell_route_available":
            return {"ok": True, "status": "sell_available", "mint": mint,
                    "trackedAmount": _token_amount(ledger_raw, decimals),
                    "onChainAmount": _token_amount(chain_raw, decimals), "broadcasted": False}
        if exc.code.startswith("sell_route_check_inconclusive"):
            route_warning = exc.code
            return {"ok": False, "status": "check_inconclusive", "reason": exc.code,
                    "mint": mint, "broadcasted": False}
        else:
            raise

    _raw, _signature, amount_raw, checked_decimals, fee_lamports, rent_quote, _plan = await _build_signed_burn(
        str(wallet["publicKey"]), None, mint, quantity, reclaim_rent=body.get("reclaimRent") is True
    )
    if external:
        await _external_burn_target(telegram_id, body, supabase_request, wallet, proof=position["_proof"])
        if len(_plan) != 1 or _plan[0]["address"] != position["_proof"]["evidenceAccount"] or not _plan[0]["close"] or rent_quote.get("netRentLamports", 0) <= 0:
            raise BurnError("external_burn_no_safe_rent_reclaim")
    if amount_raw != ledger_raw or checked_decimals != decimals:
        raise BurnError("confirmed_balance_changed_repeat_preflight")
    return {**rent_quote, "ok": True, "status": "burn_ready", "mint": mint,
            "routeUnverified": route_warning is not None, "routeWarning": route_warning,
            "trackedAmount": _token_amount(ledger_raw, decimals),
            "onChainAmount": _token_amount(chain_raw, decimals),
            "decimals": decimals, "tokenProgram": program_id,
            "feeLamports": fee_lamports, "simulated": True, "broadcasted": False}

