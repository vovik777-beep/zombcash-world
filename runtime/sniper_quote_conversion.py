"""Explicit owner-confirmed conversion of sale receipts to native SOL.

No trade slots, strategy changes, automatic sales, or synthetic SOL P/L.
The signature is durably reserved before a signed payload is sent.
"""
from __future__ import annotations
import logging
import re
import uuid
from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone

from sniper_execution import (
    SOL_MINT, get_wallet_token_balance, simulate_jupiter_sell,
    execute_jupiter_local_trade, fetch_signature_status, fetch_confirmed_transaction,
    fetch_wallet_signatures_since_with_status, _solana_rpc_call, live_execution_ready,
)
from sniper_live_transaction import extract_live_fill

log = logging.getLogger(__name__)
MINT_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
# Manual conversion only. Never use a wide automated strategy slippage here.
MANUAL_SLIPPAGE_BPS = 100


def _decimal(value):
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError("invalid_conversion_amount") from None
    if not result.is_finite() or result < 0:
        raise ValueError("invalid_conversion_amount")
    return result


def _quantity(info, balance):
    if info.get("blocked") is not False:
        raise ValueError("mint_has_active_trading_position_or_order")
    chain_amount = _decimal(balance["amount"])
    amount = chain_amount if info.get("assetScope") == "wallet_asset" else min(_decimal(info["available"]), chain_amount)
    decimals = int(balance["decimals"])
    if not 0 <= decimals <= 18 or amount <= 0 or amount != amount.quantize(Decimal(1).scaleb(-decimals)):
        raise ValueError("no_confirmed_convertible_amount")
    return amount


async def _rpc(request, name, **payload):
    return await request("POST", "rpc/" + name, payload=payload)


async def _finish(request, owner, latest, status, fill=None):
    return await _rpc(request, "sniper_quote_conversion_finish",
        p_telegram_id=owner, p_request_id=latest["requestId"],
        p_signature=latest["signature"], p_status=status,
        p_received_sol=fill["solAmount"] if fill else None,
        p_fee_sol=fill["feeSol"] if fill else None)


async def _reconcile(request, owner, wallet, mint, latest):
    """No rebroadcast. Confirm using the exact wallet token debit and chain SOL."""
    if latest.get("status") != "pending":
        return latest
    sig = latest["signature"]
    tx = await fetch_confirmed_transaction(sig, attempts=1)
    if isinstance(tx, dict) and isinstance(tx.get("meta"), dict):
        if tx["meta"].get("err") is not None:
            await _finish(request, owner, latest, "failed")
            return dict(latest, status="failed")
        fill = extract_live_fill(tx, wallet_public_key=str(wallet["publicKey"]), mint=mint, side="sell")
        if not isinstance(fill, dict) or fill.get("quoteMint") or _decimal(fill.get("tokenAmount")) != _decimal(latest["amount"]):
            return dict(latest, note="conversion_fill_needs_review")
        net = fill.get("walletNetLamports")
        fee = fill.get("feeLamports")
        native_lamports = net + fee + int(fill.get("tokenAccountLamportsDelta") or 0) if isinstance(net,int) and isinstance(fee,int) else 0
        # Do not label a wrapped-SOL-only settlement as native wallet SOL.
        if not isinstance(net, int) or not isinstance(fee, int) or fee < 0 or native_lamports<=0 or Decimal(native_lamports)/Decimal(1000000000)!=_decimal(fill.get("solAmount")):
            return dict(latest, note="conversion_wallet_delta_needs_review")
        await _rpc(request, "sniper_wallet_transaction_upsert",
            p_telegram_id=owner, p_wallet_id=str(wallet["walletId"]),
            p_signature=sig, p_slot=fill.get("slot"), p_block_time=fill.get("blockTime"),
            p_net_lamports=net, p_fee_lamports=fee,
            p_direction="incoming" if net>0 else "outgoing" if net<0 else "neutral",
            p_accounting_status="confirmed")
        if await _finish(request, owner, latest, "confirmed", fill) is not True:
            return latest
        return dict(latest, status="confirmed", receivedSol=fill["solAmount"], feeSol=fill["feeSol"],
                    walletNetLamports=net)
    status = await fetch_signature_status(sig)
    if isinstance(status, dict) and status.get("err") is not None:
        await _finish(request, owner, latest, "failed")
        return dict(latest, status="failed")
    # Null is not a failed swap. Only release after expiry and complete wallet
    # history confirms the signature is absent; RPC errors keep the reservation.
    height = latest.get("lastValidBlockHeight")
    if status is None and tx is None and height is not None:
        now_height = await _solana_rpc_call("getBlockHeight", [{"commitment":"finalized"}])
        created = datetime.fromisoformat(str(latest["createdAt"]).replace("Z","+00:00"))
        age = (datetime.now(timezone.utc)-created).total_seconds()
        if isinstance(now_height,int) and now_height>int(height)+32 and age>=180:
            history = await fetch_wallet_signatures_since_with_status(str(wallet["publicKey"]), int(created.timestamp())-5)
            if isinstance(history,dict) and history.get("complete") is True and not any(
                x.get("signature")==sig for x in history.get("signatures",[]) if isinstance(x,dict)):
                bal = await get_wallet_token_balance(str(wallet["publicKey"]),mint)
                if _decimal(bal.get("amount")) >= _decimal(latest["amount"]):
                    await _finish(request, owner, latest, "failed")
                    return dict(latest, status="failed", note="signature_absent_after_expiry")
    return latest


async def handle_quote_conversion(owner, body, request):
    mint = str(body.get("mint") or "")
    action = str(body.get("action") or "")
    if not MINT_RE.fullmatch(mint) or mint==SOL_MINT or action not in ("preview","convert","reconcile"):
        raise ValueError("invalid_quote_conversion")
    wallet = await _rpc(request,"sniper_wallet_get",p_telegram_id=owner)
    if not isinstance(wallet,dict) or wallet.get("status")!="active" or wallet.get("custodyMode")!="managed" or not wallet.get("walletId") or not wallet.get("publicKey"):
        raise ValueError("active_managed_wallet_required")
    info = await _rpc(request,"sniper_quote_conversion_info",p_telegram_id=owner,p_mint=mint)
    if not isinstance(info,dict) or str(info.get("walletId"))!=str(wallet["walletId"]):
        raise ValueError("conversion_ledger_unavailable")
    latest = info.get("latest")
    if isinstance(latest,dict) and latest.get("status")=="pending":
        return dict(await _reconcile(request,owner,wallet,mint,latest),ok=True,mint=mint)
    if action=="reconcile":
        return dict(latest or {"status":"none"},ok=True,mint=mint)
    if not live_execution_ready():
        raise ValueError("conversion_execution_unavailable")
    balance = await get_wallet_token_balance(str(wallet["publicKey"]),mint)
    qty = _quantity(info,balance)
    scope = info.get("assetScope", "sale_receipt")
    if scope not in ("sale_receipt", "wallet_asset"):
        raise ValueError("conversion_ledger_unavailable")
    if action=="preview":
        simulation = await simulate_jupiter_sell(public_key=str(wallet["publicKey"]),mint=mint,
            amount=qty,max_slippage_bps=MANUAL_SLIPPAGE_BPS)
        if simulation.get("ok") is not True:
            raise ValueError("conversion_simulation_rejected")
        minimum=int(str(simulation.get("minAmountOut") or "0"))
        output=int(str(simulation.get("outAmount") or "0"))
        if not 0<minimum<=output:
            raise ValueError("conversion_quote_unavailable")
        cost = simulation.get("manualCostLamports")
        if type(cost) is not int or cost < 0:
            raise ValueError("conversion_cost_unavailable")
        if minimum <= cost:
            return {"ok":False,"status":"uneconomic","mint":mint,"amount":str(qty),
                    "outLamports":str(output),"minOutLamports":str(minimum),
                    "costLamports":str(cost),"netMinLamports":str(minimum-cost)}
        return {"ok":True,"status":"ready","mint":mint,"amount":str(qty),
                "costLamports":str(cost),"netMinLamports":str(minimum-cost),"assetScope":scope,
                "walletBalance":str(balance["amount"]),"outLamports":str(output),
                "minOutLamports":str(minimum),"slippageBps":MANUAL_SLIPPAGE_BPS,
                "requestId":str(uuid.uuid4())}
    expected_confirmation = "CONVERT WALLET ASSET TO SOL" if scope == "wallet_asset" else "CONVERT RECEIPT TO SOL"
    if body.get("confirmation")!=expected_confirmation or (scope=="wallet_asset" and body.get("assetScope")!=scope):
        raise ValueError("explicit_conversion_confirmation_required")
    req = str(uuid.UUID(str(body.get("requestId") or "")))
    if _decimal(body.get("amount"))!=qty:
        raise ValueError("conversion_balance_changed_repeat_preview")
    min_out=int(str(body.get("minOutLamports") or "0"))
    if min_out<=0:
        raise ValueError("conversion_quote_unavailable")
    # A fresh quote must meet the displayed minimum, then reserve signature.
    secret = await _rpc(request,"sniper_wallet_secret",p_telegram_id=owner)
    if not isinstance(secret,str) or not secret:
        raise ValueError("managed_wallet_secret_unavailable")
    reserved = None

    async def claim(signature,height):
        nonlocal reserved
        if not getattr(request,"db_available",lambda:True)():
            raise ValueError("conversion_database_unavailable")
        fresh_balance = await get_wallet_token_balance(str(wallet["publicKey"]),mint)
        if _quantity(info,fresh_balance) != qty:
            raise ValueError("conversion_balance_changed_repeat_preview")
        claim_rpc = "sniper_wallet_asset_conversion_claim" if "assetScope" in info else "sniper_quote_conversion_claim"
        extra = {"p_asset_scope":scope} if "assetScope" in info else {}
        if await _rpc(request,claim_rpc,
             p_telegram_id=owner,p_wallet_id=str(wallet["walletId"]),p_mint=mint,
             p_request_id=req,p_amount=str(qty),p_min_out_lamports=min_out,
             p_signature=signature,p_last_valid_block_height=int(height) if height is not None else None,**extra) is not True:
            raise ValueError("conversion_already_reserved")
        reserved={"requestId":req,"signature":signature,"status":"pending","amount":str(qty)}
        if not getattr(request,"db_available",lambda:True)():
            raise ValueError("conversion_database_unavailable_after_claim")

    try:
        await execute_jupiter_local_trade(public_key=str(wallet["publicKey"]),
            secret_key_base58=secret,mint=mint,side="sell",amount=qty,
            max_slippage_bps=MANUAL_SLIPPAGE_BPS,manual_min_out_lamports=min_out,before_broadcast=claim)
        if reserved is None:
            raise ValueError("conversion_not_reserved")
        # Even a Jupiter success is not final until the on-chain fill is parsed.
        try:
            current=await _rpc(request,"sniper_quote_conversion_info",p_telegram_id=owner,p_mint=mint)
            if isinstance(current,dict) and isinstance(current.get("latest"),dict):
                reserved=current["latest"]
            reserved=await _reconcile(request,owner,wallet,mint,reserved)
        except Exception as exc:
            log.info("Manual conversion awaiting chain reconciliation (%s)",type(exc).__name__)
        return dict(reserved,ok=True,mint=mint)
    except Exception:
        if reserved is not None:
            return dict(reserved,ok=True,mint=mint)
        raise
    finally:
        secret=None
