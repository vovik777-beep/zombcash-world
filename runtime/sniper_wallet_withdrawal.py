"""Explicit, authenticated withdrawal of managed Solana wallet assets.

Withdrawals are never started by a worker. The API calls this module only after a
user action; the destination and eligible Telegram account are deployment allow-listed.
"""
from __future__ import annotations

import asyncio
import base64
import os
import re
import struct
import uuid
from decimal import Decimal, InvalidOperation
from typing import Any

from aiohttp import ClientSession, ClientTimeout
from solders.hash import Hash
from solders.instruction import AccountMeta, Instruction
from solders.keypair import Keypair
from solders.message import Message
from solders.pubkey import Pubkey
from solders.transaction import Transaction

SYSTEM_PROGRAM = "11111111111111111111111111111111"
TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
ASSOCIATED_TOKEN_PROGRAM = "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL"
PUBKEY_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
SIGNATURE_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{80,100}$")


class WithdrawalError(RuntimeError):
    def __init__(self, code: str, *, safe_to_retry: bool = True):
        super().__init__(code)
        self.code = code
        self.safe_to_retry = safe_to_retry


def _rpc_url() -> str:
    value = os.getenv("HELIUS_RPC_URL", "").strip()
    if not value.startswith("https://"):
        raise WithdrawalError("withdrawal_execution_rpc_not_configured")
    return value


async def _rpc(method: str, params: list, *, timeout_seconds: int = 12) -> Any:
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    timeout = ClientTimeout(total=timeout_seconds, connect=4)
    try:
        async with ClientSession(timeout=timeout) as session:
            async with session.post(_rpc_url(), json=payload) as response:
                body = await response.json(content_type=None)
                if response.status != 200 or not isinstance(body, dict) or body.get("error"):
                    raise WithdrawalError("solana_rpc_" + method.lower() + "_failed")
                return body.get("result")
    except WithdrawalError:
        raise
    except Exception as exc:
        raise WithdrawalError("solana_rpc_" + method.lower() + "_unavailable") from exc


def _account_meta(pubkey: Pubkey, signer: bool, writable: bool) -> AccountMeta:
    return AccountMeta(pubkey, signer, writable)


def _token_accounts_result(result: Any, owner: str, mint: str) -> tuple[list[dict], int, int, str]:
    values = result.get("value") if isinstance(result, dict) else None
    if not isinstance(values, list):
        raise WithdrawalError("token_account_list_invalid")
    rows = []
    total = 0
    decimals = None
    program_id = None
    for row in values:
        try:
            account = row["account"]
            info = account["data"]["parsed"]["info"]
            amount = info["tokenAmount"]
            if info.get("owner") != owner or info.get("mint") != mint:
                continue
            raw = amount.get("amount")
            dec = amount.get("decimals")
            pid = str(account.get("owner") or "")
            if not isinstance(raw, str) or not raw.isdigit() or not isinstance(dec, int) or isinstance(dec, bool) or not 0 <= dec <= 18:
                raise ValueError("invalid_token_amount")
            if pid not in {TOKEN_PROGRAM, TOKEN_2022_PROGRAM}:
                raise ValueError("unsupported_token_program")
            if decimals is not None and (decimals != dec or program_id != pid):
                raise ValueError("token_mint_metadata_mismatch")
            decimals, program_id = dec, pid
            if int(raw) > 0:
                rows.append({"address": str(row["pubkey"]), "amount": int(raw)})
                total += int(raw)
        except (KeyError, TypeError, ValueError) as exc:
            raise WithdrawalError("token_account_parse_failed") from exc
    return rows, total, decimals or 0, program_id or ""


async def _build_signed_withdrawal(public_key: str, secret: str, kind: str, mint: str | None, destination_address: str, reserve_lamports: int) -> tuple[bytes, str, int, int]:
    try:
        keypair = Keypair.from_base58_string(secret)
        owner = Pubkey.from_string(public_key)
        destination = Pubkey.from_string(destination_address)
    except Exception as exc:
        raise WithdrawalError("withdrawal_key_or_destination_invalid") from exc
    if str(keypair.pubkey()) != public_key:
        raise WithdrawalError("withdrawal_wallet_key_mismatch")
    if str(destination) == public_key:
        raise WithdrawalError("withdrawal_destination_is_source")
    if not PUBKEY_RE.fullmatch(str(destination)):
        raise WithdrawalError("withdrawal_destination_invalid")

    instructions: list[Instruction] = []
    amount_raw = 0
    fee_lamports = 0
    destination_ata_missing = False
    if kind == "sol":
        balance = await _rpc("getBalance", [public_key, {"commitment": "confirmed"}])
        lamports = balance.get("value") if isinstance(balance, dict) else None
        if not isinstance(lamports, int) or isinstance(lamports, bool) or lamports <= 0:
            raise WithdrawalError("sol_balance_invalid")
        reserve = int(reserve_lamports)
        if reserve < 5000000 or reserve > 1000000000:
            raise WithdrawalError("sol_reserve_configuration_invalid")
        instructions = [Instruction(
            Pubkey.from_string(SYSTEM_PROGRAM),
            struct.pack("<IQ", 2, 1),
            [_account_meta(owner, True, True), _account_meta(destination, False, True)],
        )]
        latest = await _rpc("getLatestBlockhash", [{"commitment": "confirmed"}])
        blockhash_text = (((latest or {}).get("value") or {}).get("blockhash"))
        if not isinstance(blockhash_text, str):
            raise WithdrawalError("latest_blockhash_unavailable")
        blockhash = Hash.from_string(blockhash_text)
        fee_message = Message.new_with_blockhash(instructions, owner, blockhash)
        fee_result = await _rpc("getFeeForMessage", [base64.b64encode(bytes(fee_message)).decode("ascii"), {"commitment": "confirmed"}])
        fee_value = fee_result.get("value") if isinstance(fee_result, dict) else None
        if not isinstance(fee_value, int) or fee_value < 0:
            raise WithdrawalError("withdrawal_fee_quote_unavailable")
        fee_lamports = fee_value
        amount_raw = lamports - reserve - fee_lamports
        if amount_raw <= 0:
            raise WithdrawalError("insufficient_sol_after_reserve_and_fee")
        instructions = [Instruction(
            Pubkey.from_string(SYSTEM_PROGRAM),
            struct.pack("<IQ", 2, amount_raw),
            [_account_meta(owner, True, True), _account_meta(destination, False, True)],
        )]
    elif kind == "token":
        if not mint or not PUBKEY_RE.fullmatch(mint):
            raise WithdrawalError("withdrawal_mint_invalid")
        mint_key = Pubkey.from_string(mint)
        token_results = await asyncio.gather(*[
            _rpc("getTokenAccountsByOwner", [public_key, {"mint": mint}, {"encoding": "jsonParsed", "commitment": "confirmed"}])
        ])
        accounts, amount_raw, decimals, program_id = _token_accounts_result(token_results[0], public_key, mint)
        if amount_raw <= 0 or not accounts:
            raise WithdrawalError("token_balance_empty")
        if len(accounts) > 8:
            raise WithdrawalError("too_many_token_accounts_for_safe_single_transfer")
        token_program = Pubkey.from_string(program_id)
        ata_program = Pubkey.from_string(ASSOCIATED_TOKEN_PROGRAM)
        destination_ata, _ = Pubkey.find_program_address(
            [bytes(destination), bytes(token_program), bytes(mint_key)], ata_program
        )
        destination_info = await _rpc("getAccountInfo", [str(destination_ata), {"encoding": "base64", "commitment": "confirmed"}])
        if not isinstance(destination_info, dict):
            raise WithdrawalError("destination_token_account_lookup_failed")
        destination_ata_missing = destination_info.get("value") is None
        if destination_ata_missing:
            instructions.append(Instruction(
                ata_program, bytes([1]),
                [
                    _account_meta(owner, True, True),
                    _account_meta(destination_ata, False, True),
                    _account_meta(destination, False, False),
                    _account_meta(mint_key, False, False),
                    _account_meta(Pubkey.from_string(SYSTEM_PROGRAM), False, False),
                    _account_meta(token_program, False, False),
                ],
            ))
        for account in accounts:
            instructions.append(Instruction(
                token_program,
                bytes([12]) + int(account["amount"]).to_bytes(8, "little") + bytes([decimals]),
                [
                    _account_meta(Pubkey.from_string(account["address"]), False, True),
                    _account_meta(mint_key, False, False),
                    _account_meta(destination_ata, False, True),
                    _account_meta(owner, True, False),
                ],
            ))
    else:
        raise WithdrawalError("withdrawal_kind_invalid")

    if kind == "token":
        latest = await _rpc("getLatestBlockhash", [{"commitment": "confirmed"}])
        blockhash_text = (((latest or {}).get("value") or {}).get("blockhash"))
        if not isinstance(blockhash_text, str):
            raise WithdrawalError("latest_blockhash_unavailable")
        blockhash = Hash.from_string(blockhash_text)
    transaction = Transaction.new_signed_with_payer(instructions, owner, [keypair], blockhash)
    if kind == "token":
        fee_result = await _rpc("getFeeForMessage", [
            base64.b64encode(bytes(transaction.message)).decode("ascii"),
            {"commitment": "confirmed"},
        ])
        fee_value = fee_result.get("value") if isinstance(fee_result, dict) else None
        if not isinstance(fee_value, int) or fee_value < 0:
            raise WithdrawalError("withdrawal_fee_quote_unavailable")
        fee_lamports = fee_value
        balance_result = await _rpc("getBalance", [public_key, {"commitment": "confirmed"}])
        source_lamports = balance_result.get("value") if isinstance(balance_result, dict) else None
        reserve = int(reserve_lamports)
        rent_buffer = 5000000 if destination_ata_missing else 0
        if not isinstance(source_lamports, int) or source_lamports < reserve + rent_buffer + fee_lamports:
            raise WithdrawalError("insufficient_sol_for_token_transfer_fee_and_reserve")
    raw = bytes(transaction)
    if len(raw) > 1232:
        raise WithdrawalError("withdrawal_transaction_too_large")
    signature = str(transaction.signatures[0]) if transaction.signatures else ""
    if not SIGNATURE_RE.fullmatch(signature):
        raise WithdrawalError("withdrawal_signature_invalid")
    simulation = await _rpc("simulateTransaction", [
        base64.b64encode(raw).decode("ascii"),
        {"encoding": "base64", "sigVerify": True, "commitment": "confirmed"},
    ])
    sim_value = simulation.get("value") if isinstance(simulation, dict) else None
    if not isinstance(sim_value, dict) or sim_value.get("err") is not None:
        raise WithdrawalError("withdrawal_simulation_failed")
    return raw, signature, amount_raw, fee_lamports


async def handle_withdrawal(telegram_id: int, body: dict, supabase_request, *, preview: bool = False) -> dict:
    # Fail closed for every withdrawal entry point, including parked-token preview.
    # Re-enable only after the configured source and destination wallets are verified.
    if os.getenv("SNIPER_WALLET_WITHDRAWAL_ENABLED", "false").strip().lower() not in {"1", "true", "yes", "on"}:
        raise WithdrawalError("withdrawal_feature_disabled_pending_wallet_verification")
    if not isinstance(body, dict) or (not preview and body.get("confirmation") != "WITHDRAW ASSET"):
        raise WithdrawalError("explicit_withdrawal_confirmation_required")
    config = await supabase_request(
        "POST", "rpc/sniper_wallet_withdrawal_config_get",
        payload={"p_telegram_id": int(telegram_id)},
    )
    if not isinstance(config, dict) or config.get("enabled") is not True:
        raise WithdrawalError("withdrawal_database_config_missing_or_disabled")
    allowed_source = str(config.get("source_wallet") or "").strip()
    destination = str(config.get("destination") or "").strip()
    try:
        reserve_lamports = int(config.get("sol_reserve_lamports"))
    except (TypeError, ValueError) as exc:
        raise WithdrawalError("withdrawal_database_reserve_invalid") from exc
    if (not PUBKEY_RE.fullmatch(allowed_source) or not PUBKEY_RE.fullmatch(destination)
            or allowed_source == destination or not 5000000 <= reserve_lamports <= 1000000000):
        raise WithdrawalError("withdrawal_database_config_invalid")
    try:
        request_id = str(uuid.UUID(str(body.get("requestId") or ""))) if not preview else None
    except Exception as exc:
        raise WithdrawalError("withdrawal_request_id_invalid") from exc
    kind = str(body.get("kind") or "").lower()
    mint = str(body.get("mint") or "").strip() or None
    if kind not in {"sol", "token"} or (kind == "token" and not mint) or (kind == "sol" and mint):
        raise WithdrawalError("withdrawal_asset_invalid")

    wallet = await supabase_request("POST", "rpc/sniper_wallet_get", payload={"p_telegram_id": int(telegram_id)})
    if (not isinstance(wallet, dict) or wallet.get("status") != "active"
            or wallet.get("custodyMode") != "managed"
            or wallet.get("publicKey") != allowed_source):
        raise WithdrawalError("active_allowlisted_managed_wallet_required")
    settings = await supabase_request("POST", "rpc/sniper_user_settings_get", payload={"p_telegram_id": int(telegram_id)})
    if isinstance(settings, dict) and (settings.get("live_armed") is True or settings.get("enabled") is True and settings.get("mode") == "live"):
        raise WithdrawalError("pause_live_trading_before_withdrawal")
    positions = await supabase_request("POST", "rpc/sniper_live_parked_positions", payload={"p_telegram_id": int(telegram_id)})
    if not isinstance(positions, list):
        raise WithdrawalError("position_state_unavailable")
    open_positions = [p for p in positions if isinstance(p, dict) and p.get("position_status") == "open"]
    if kind == "sol" and open_positions:
        raise WithdrawalError("close_or_park_open_positions_before_sol_withdrawal")
    if kind == "token" and any(str(p.get("mint") or "") == mint for p in open_positions):
        raise WithdrawalError("park_or_close_this_token_position_before_withdrawal")

    position_id = str(body.get("positionId") or "")
    tracked_raw = None
    if position_id or preview:
        if kind != "token" or not position_id:
            raise WithdrawalError("parked_transfer_position_required")
        matching = [p for p in positions if isinstance(p,dict) and str(p.get("mint") or "") == mint]
        if len(matching) != 1 or str(matching[0].get("position_id") or "") != position_id or matching[0].get("position_status") != "parked":
            raise WithdrawalError("current_parked_position_not_found")
        if matching[0].get("latest_sell_status") in {"prepared","broadcasting","submitted","unknown"} or (matching[0].get("latest_sell_status")=="confirmed" and matching[0].get("latest_sell_fill_exists") is not True):
            raise WithdrawalError("pending_live_order_reconciliation_required")
        burns = await supabase_request("POST","rpc/sniper_wallet_burn_status",payload={"p_telegram_id":int(telegram_id)})
        if not isinstance(burns,list) or burns:
            raise WithdrawalError("pending_wallet_burn_reconciliation_required")
        token_result = await _rpc("getTokenAccountsByOwner", [allowed_source, {"mint":mint}, {"encoding":"jsonParsed","commitment":"confirmed"}])
        _, chain_raw, decimals, _ = _token_accounts_result(token_result,allowed_source,mint)
        try:
            quantity = Decimal(str(matching[0]["quantity"]))
            raw_quantity = quantity * (Decimal(10) ** decimals)
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise WithdrawalError("parked_position_quantity_invalid") from exc
        if not raw_quantity.is_finite() or raw_quantity <= 0 or raw_quantity != raw_quantity.to_integral_value() or int(raw_quantity) != chain_raw:
            raise WithdrawalError("parked_transfer_requires_exact_chain_balance")
        tracked_raw = int(raw_quantity)
        if not preview and (str(body.get("expectedAmountRaw")) != str(tracked_raw) or body.get("expectedDestination") != destination):
            raise WithdrawalError("parked_transfer_changed_repeat_preview")

    pending = await supabase_request("POST", "rpc/sniper_wallet_withdrawal_preflight", payload={"p_telegram_id": int(telegram_id)})
    if not isinstance(pending, dict) or int(pending.get("pending_orders") or 0) > 0:
        raise WithdrawalError("pending_live_order_reconciliation_required")
    if preview and pending.get("active_withdrawal"):
        raise WithdrawalError("pending_wallet_withdrawal_reconciliation_required")

    secret = await supabase_request("POST", "rpc/sniper_wallet_secret", payload={"p_telegram_id": int(telegram_id)})
    if not isinstance(secret, str) or not secret:
        raise WithdrawalError("managed_wallet_secret_unavailable")

    raw, signature, amount_raw, fee_lamports = await _build_signed_withdrawal(
        str(wallet["publicKey"]), secret, kind, mint, destination, reserve_lamports
    )
    if tracked_raw is not None and amount_raw != tracked_raw:
        raise WithdrawalError("parked_transfer_changed_repeat_preview")
    if preview:
        return {"ok":True,"status":"transfer_ready","mint":mint,"trackedAmount":str(quantity),
                "onChainAmount":str(quantity),"amountRaw":str(amount_raw),"destination":destination,
                "feeLamports":fee_lamports,"destinationAccountRentPossible":True,"simulated":True,"broadcasted":False}
    claim_payload = {
        "p_request_id": request_id, "p_telegram_id": int(telegram_id),
        "p_wallet_id": wallet.get("walletId"), "p_mint": mint,
        "p_destination": destination, "p_amount_raw": str(amount_raw),
    }
    if tracked_raw is not None:
        claim_payload.update({"p_position_id":position_id,"p_decimals":decimals})
        claim = await supabase_request("POST","rpc/sniper_wallet_parked_transfer_claim",payload=claim_payload)
    else:
        claim_payload["p_kind"]=kind
        claim = await supabase_request("POST","rpc/sniper_wallet_withdrawal_claim",payload=claim_payload)
    if not isinstance(claim, dict):
        raise WithdrawalError("withdrawal_claim_invalid")
    expected = (str(request_id), str(telegram_id), str(wallet.get("walletId")), kind, mint, destination, str(amount_raw))
    actual = (str(claim.get("request_id")), str(claim.get("telegram_id")), str(claim.get("wallet_id")),
              str(claim.get("kind")), claim.get("mint"), str(claim.get("destination")), str(claim.get("amount_raw")))
    if actual != expected:
        return {"ok": False, "status": str(claim.get("status") or "unknown"),
                "error": "Another withdrawal is already active for this wallet.",
                "requestId": claim.get("request_id"), "signature": claim.get("signature")}
    if claim.get("claimed") is not True:
        return {"ok": claim.get("status") == "confirmed", "status": claim.get("status"),
                "requestId": claim.get("request_id") or request_id, "signature": claim.get("signature"),
                "note": "An existing or concurrent withdrawal owns the wallet lock; no duplicate transaction was broadcast."}

    await supabase_request("POST", "rpc/sniper_wallet_withdrawal_update", payload={
        "p_request_id": request_id, "p_status": "broadcasting",
        "p_signature": signature, "p_error_code": None,
    })
    try:
        result = await _rpc("sendTransaction", [
            base64.b64encode(raw).decode("ascii"),
            {"encoding": "base64", "preflightCommitment": "confirmed", "maxRetries": 3},
        ], timeout_seconds=20)
        if result != signature:
            await supabase_request("POST", "rpc/sniper_wallet_withdrawal_update", payload={
                "p_request_id": request_id, "p_status": "unknown",
                "p_signature": signature, "p_error_code": "broadcast_signature_mismatch",
            })
            return {"ok": False, "status": "unknown", "requestId": request_id, "signature": signature}
    except WithdrawalError as exc:
        # A failed RPC response is not proof that the transaction was not relayed.
        await supabase_request("POST", "rpc/sniper_wallet_withdrawal_update", payload={
            "p_request_id": request_id, "p_status": "unknown",
            "p_signature": signature, "p_error_code": exc.code,
        })
        return {"ok": False, "status": "unknown", "requestId": request_id, "signature": signature,
                "note": "Broadcast outcome is uncertain. Do not retry; check the signature."}

    await supabase_request("POST", "rpc/sniper_wallet_withdrawal_update", payload={
        "p_request_id": request_id, "p_status": "submitted",
        "p_signature": signature, "p_error_code": None,
    })
    for attempt in range(8):
        try:
            status_result = await _rpc("getSignatureStatuses", [[signature], {"searchTransactionHistory": True}])
        except WithdrawalError as exc:
            await supabase_request("POST", "rpc/sniper_wallet_withdrawal_update", payload={
                "p_request_id": request_id, "p_status": "unknown",
                "p_signature": signature, "p_error_code": exc.code,
            })
            return {"ok": False, "status": "unknown", "requestId": request_id, "signature": signature,
                    "note": "The transaction was broadcast but confirmation lookup failed. Do not retry."}
        values = status_result.get("value") if isinstance(status_result, dict) else None
        status = values[0] if isinstance(values, list) and values else None
        if isinstance(status, dict):
            if status.get("err") is not None:
                await supabase_request("POST", "rpc/sniper_wallet_withdrawal_update", payload={
                    "p_request_id": request_id, "p_status": "failed",
                    "p_signature": signature, "p_error_code": "onchain_transaction_failed",
                })
                return {"ok": False, "status": "failed", "requestId": request_id, "signature": signature}
            if status.get("confirmationStatus") in {"confirmed", "finalized"}:
                await supabase_request("POST", "rpc/sniper_wallet_withdrawal_update", payload={
                    "p_request_id": request_id, "p_status": "confirmed",
                    "p_signature": signature, "p_error_code": None,
                })
                return {"ok": True, "status": "confirmed", "requestId": request_id,
                        "signature": signature, "amountRaw": str(amount_raw),
                        "feeLamports": fee_lamports, "destination": destination}
        if attempt < 7:
            await asyncio.sleep(1)
    await supabase_request("POST", "rpc/sniper_wallet_withdrawal_update", payload={
        "p_request_id": request_id, "p_status": "unknown",
        "p_signature": signature, "p_error_code": "confirmation_timeout",
    })
    return {"ok": False, "status": "unknown", "requestId": request_id, "signature": signature,
            "note": "Transaction was broadcast but confirmation is not yet visible. Do not retry."}


async def check_withdrawal_status(telegram_id: int, supabase_request) -> dict:
    """Reconcile the single active withdrawal using its persisted signature."""
    state = await supabase_request(
        "POST", "rpc/sniper_wallet_withdrawal_preflight",
        payload={"p_telegram_id": int(telegram_id)},
    )
    if not isinstance(state, dict):
        raise WithdrawalError("withdrawal_status_unavailable")
    active = state.get("active_withdrawal")
    if not isinstance(active, dict):
        return {"ok": True, "status": "idle"}
    request_id = str(active.get("request_id") or "")
    status = str(active.get("status") or "unknown")
    signature = str(active.get("signature") or "")
    if signature and status in {"submitted", "unknown", "broadcasting"}:
        try:
            result = await _rpc("getSignatureStatuses", [[signature], {"searchTransactionHistory": True}])
            values = result.get("value") if isinstance(result, dict) else None
            chain_status = values[0] if isinstance(values, list) and values else None
        except WithdrawalError:
            chain_status = None
        if isinstance(chain_status, dict):
            if chain_status.get("err") is not None:
                await supabase_request("POST", "rpc/sniper_wallet_withdrawal_update", payload={
                    "p_request_id": request_id, "p_status": "failed",
                    "p_signature": signature, "p_error_code": "onchain_transaction_failed",
                })
                status = "failed"
            elif chain_status.get("confirmationStatus") in {"confirmed", "finalized"}:
                await supabase_request("POST", "rpc/sniper_wallet_withdrawal_update", payload={
                    "p_request_id": request_id, "p_status": "confirmed",
                    "p_signature": signature, "p_error_code": None,
                })
                status = "confirmed"
    return {
        "ok": status in {"confirmed", "idle"},
        "status": status,
        "requestId": request_id,
        "signature": signature or None,
        "errorCode": active.get("error_code"),
        "note": "Do not submit another withdrawal while this request is unresolved."
            if status not in {"confirmed", "failed", "idle"} else None,
    }
