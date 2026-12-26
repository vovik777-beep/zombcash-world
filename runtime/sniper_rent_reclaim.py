"""One-time, explicitly approved rent reclamation. No public signer endpoint.

Only the immutable, service-role-approved 2026-12-18 manifest may be used.
Each transaction returns rent to its own fee payer; no arbitrary recipient.
Signed intents are persisted before broadcast and never re-signed on ambiguity.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import hashlib
import json
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from aiohttp import ClientSession, ClientTimeout
from solders.hash import Hash
from solders.instruction import AccountMeta, Instruction
from solders.keypair import Keypair
from solders.message import Message
from solders.pubkey import Pubkey
from solders.transaction import Transaction
from sniper_wallet_withdrawal import _rpc, TOKEN_PROGRAM, TOKEN_2022_PROGRAM, ASSOCIATED_TOKEN_PROGRAM
from sniper_execution import _get_pump_curve_state, SOL_MINT
from sniper_wallet_reconciliation import wallet_transaction_delta

log = logging.getLogger("zombcash.rent_reclaim")
WALLET = "2W8h4sKW7CXc3E3ErfQmjMJD2G8Jxzfe9ZmtXqqQgDuA"
RPC = "rpc/sniper_reclaim_20261218"
MAX_BATCH = 16
MAX_FEE = 10000
APPROVED_BATCH_HASHES = (
    '7cc594bb0766472257ec0edc31a384d9b0417724fcabcca35e47ac211a1324ba',
    'f580341e7a626f5320cfc711257d5b3a514ead3dcb9e590bc161e6f2739c4dd9',
    '8d0232d59ad4f00d674b00a051eeb24d0d0a29ebd7db891edbffb9d45c5e52bf',
    '0ba234cb9b2725a4e2813db28ed3eff48e327e2949ab0d60d0b019d849a69a28',
    'af54a2b5557c4aa0387e08d69321786bd0183f5009a4abcd8f6394ee9761ca53',
    '167fe8e95b230d69ded6399668b6413f2a7a7c005d1e11e7d5e2bc0d4c4393a4',
    '40e9e0dc09bc25826229d61592baf952556e69ce7827796c8ac71f4db01a939d',
    'c1476545c32f1e4dfc5d03d0b9c113b3a68b035c254aaa5499ce17b659ddff20',
    '2530303b09371d1f2196bfbbc5a328f75c9f7add345d6b3cf1f139daee23e3c8',
    '0d5f0c1f66ed71b2e76e415f568ef7ef96dbe9dd0080c15c67e22cfe3ac1f869',
    '8b4dcee39cb691fc2dc0127dae7046800c004c5bd3efc6bb760ed04e319371d2',
    '0af1267da85530c29f57dfd1d49a606728cfb36ed461190649c6cbcd5efe7dd6',
    'ba5d27dd738f017788d191a0f5f1165e2c66eeb7e0f9f1942f10d55e6b854f3f',
    '40535e2ca971ecdd952c87789700fc19ee253c601cd297971531ce5927c28211',
    'c91ca0df15f434a058b5c32294a7e81054be7dbe6f37ed73e3b3146f15f5d417',
    '4df66dec15249e7adf9ba8951676b7c8298109b11f87d0d4d1a57a62721cf301',
    'aef77b7702cd4c83716e23841ff235598a71064a17ae95c9c4cae4218efe1ddf',
    '1123f0113d434a737134cf262f69cc46f75e3c69a3e2929d9c6f349de4cea422',
    '84d3aa663a936261e0c5ab147430f34de4db4de0666e5d8b804be753100912ba',
    '9051d850be2e7b7ed46b16c0739c22942458b3b21c6c4b5e7a17549738dabc4b',
    '972cadd9b718e6f53819e861fbd6ec1ae71aa13a3b33a217844e2c76d70cd182',
    'd4868cc1265c6c0c759f54eb54eabe4e54659afd230517710d8eb034c162211f',
    '0acb8a7262e7d7fe8b9392ae251e64b699a75f2244855d19c743b58bbbcf1528',
    '7f67d6964dbb25cc63ea456a6e2d1a4b0a205f5db35263e2e1a04ca291d743dc',
    'b0b835db4dd7fd2fb6f51a3a3990ef4df390b0ef3197e3bacb16c3e13bf6625a',
    '718b78ef04ad6c65484f80f8d2905d0ee0082b3d1fe23946af00e897b1439ac2',
    '5b12e3462719a04189446a34909ec3db0a9cc24b34bfa793f92222bd67a517ec',
    '654759b64e03ed4427f7e6fc3fb6c89191a3c0ce6872e9736198ebaef4406fea',
    '36811ab21f894c829d56ff65c11dc8b39e10d975ae2f57c453135d4bd0558f12',
    '581caaca9ab5311e594d8319c37cf50fbd5af0a7e556cfec79749b8e85b0e036',
    '897fc4de78fce9001713aba0720c7214634dabf8b4863b48587c68d7c7ba033c',
    'b538f005e904d7f5e5346d1ff39685a0e35778d6bfd0672930a047e03c155199',
    'f4aa17fa993d8bff41b84cea474f8c8c242f3d8634c4292f46eaf708e6593a52',
    '8bb29daa5ef8b20b682ccc6dd2116379fbdb8f6ddcba18b553527c4ff23bc3e7',
    '1aafd5985adec0a08482725a7f4720be4ce84657947d82f2f51823b891cf0875',
    'd152c2c0972df9be2bcf3469980a95cbe65250b989914be272d3278c40fc945c',
    '862dbee08f15dc7d5427d9e247c13c67cd66cc7b7e036114bd92e95e692903e5',
    'bbc07bfd73361316cacef7c616cc696c9d36a53325b4a275864c35e218afee32',
    'aa1ea845c78e6631fd3f5d6fbad1967706aa7d3c1586212fb46aaa19167c681b',
    '43b7a2b2c303060e8f48c3b1edef9e9755abd3941c5b3d7924784c27f977c77b',
    '07dc72a89352fa4dbd5b0ad17f53ad6a8fc9b43d7f420be898ae71284b021d20',
    '77fc74e995ee34a05877e3e8509ce0d287e35347cd4c8c6bd1d475777f6e32d4',
    '071e86f8a050124bd9c7326cd98435369cd4b8fbb15a0349ecfe2c37e15fc02e',
    'e50bc94117823f081459fb1c4b541b6bc5e74dc3db959ef9e30c4b72ec998b6c',
    '3522e0dad83ec099f708e71308d6c442d11ec63ef10b51600f6217dd6e25b6df',
    'ce6e82899221972e969e8e852cb01100922a86fdb6122f158e163018531e96fb',
    'aa4f6ee3665834f217db46f16eb4bba2c3fe65cb106077d957d458ee815b00f1',
    '426807b2a6ee1c54fd2ae36ac711de9246c464d6dd83f9e0f40a27054cc47330',
    'a60ccd26b892ce95c59d8e4d988b2b1dcae72879f368334f0db4a086598481fc',
    'd3bf37b7d2b3db7a6d5b2d85e652e5727d69fdebc21930d59ea2f2a4d3690238',
    '81e322a1183b782289bf023252a84bc9ea7bc730bb94e5fa773e9677d2624a6a',
    'c1c23524f8276c6f4f267d9e0e8fe2cd9fbf5afed496250352d2b95321b56457',
    'e0c3de82f166e169417fbe0e40106f2c5ef0653e53092f3aaf59b6eed31330b6',
    'df746b682fdaff643163191533ba851d54c2efdc2cbac0fead57e636e4b41ef2',
    'bb39e0adcd66fbfb2c50a905e28c1592a9f2b3f52b70dd7a131d86c3ef96c5bf',
    'f5bbc71e5d48b1dccb4b436fd98ac788de80b97f37d73453da3b50c7d86c1804',
    '0b0706aefcf028d8e3900edb5b03a35499a65e059d7038c087dfdef2faaf71b6',
    'e9df5402d71794e0566a3aa7735fa3a3e732f0e8c87f899f640e228c421989cd',
    'a699620bedde5c4e192ed1594c638ed99d024521336806b86b6afa66bca18890',
    '20896b058951cd3dc1fb3f47c9e882ea09e07a70ee34e4999037de55eee311e7',
    '4765e753c7f1521bf5f2a297bc445b7282498a81d5a05304a5c8799229cd28fd',
)


class ReclaimRejected(RuntimeError):
    pass


def _verify_approved(batch):
    number = batch.get("batch_no")
    if type(number) is not int or not 1 <= number <= len(APPROVED_BATCH_HASHES):
        raise ReclaimRejected("manifest_not_approved")
    digest = hashlib.sha256(json.dumps({"kind":batch.get("kind"),"items":batch.get("items")},
        sort_keys=True,separators=(",",":")).encode()).hexdigest()
    if digest != APPROVED_BATCH_HASHES[number-1]:
        raise ReclaimRejected("manifest_not_approved")


def _account_diagnostic_reasons(item: dict, account: dict) -> list[str]:
    """Explain fail-closed account checks; never used to authorize a reclaim."""
    reasons = []
    try:
        data = account["data"]
        parsed = data["parsed"]
        info = parsed["info"]
        raw = info["tokenAmount"]
        if not isinstance(raw, dict):
            return ["rpc_data_missing_or_malformed"]
    except (KeyError, TypeError, AttributeError):
        return ["rpc_data_missing_or_malformed"]

    try:
        owner = Pubkey.from_string(WALLET)
        mint = Pubkey.from_string(item["mint"])
        if str(mint) == SOL_MINT:
            reasons.append("native_sol_mint_not_reclaimable")
        program = Pubkey.from_string(item["program"])
        ata, _ = Pubkey.find_program_address(
            [bytes(owner), bytes(program), bytes(mint)],
            Pubkey.from_string(ASSOCIATED_TOKEN_PROGRAM),
        )
        if str(ata) != item.get("address"):
            reasons.append("noncanonical_ata")
    except (KeyError, TypeError, ValueError, AttributeError):
        reasons.append("invalid_pubkey_or_ata_derivation")

    if item.get("program") not in (TOKEN_PROGRAM, TOKEN_2022_PROGRAM):
        reasons.append("unsupported_token_program")
    if account.get("owner") != item.get("program"):
        reasons.append("token_program_owner_mismatch")
    if account.get("executable") is not False:
        reasons.append("account_executable_or_flag_missing")
    if parsed.get("type") != "account":
        reasons.append("parsed_account_type_mismatch")
    if info.get("owner") != WALLET:
        reasons.append("token_authority_not_managed_wallet")
    if info.get("mint") != item.get("mint"):
        reasons.append("mint_mismatch")
    if info.get("state") != "initialized":
        reasons.append("account_not_initialized")
    if info.get("isNative") is not False:
        reasons.append("native_account_or_flag_missing")
    if info.get("delegate") is not None:
        reasons.append("delegate_present")
    if info.get("closeAuthority") not in (None, WALLET):
        reasons.append("unsupported_close_authority")

    amount = raw.get("amount")
    decimals = raw.get("decimals")
    if amount != str(item.get("amount")):
        reasons.append("token_amount_mismatch")
    if amount != "0":
        reasons.append("token_amount_nonzero")
    if type(decimals) is not int or not 0 <= decimals <= 18:
        reasons.append("invalid_decimals")
    elif decimals != item.get("decimals"):
        reasons.append("decimals_mismatch")

    lamports = account.get("lamports")
    if type(lamports) is not int or lamports <= 0:
        reasons.append("invalid_or_zero_rent")
    elif lamports != item.get("rent"):
        reasons.append("rent_lamports_mismatch")

    extensions = info.get("extensions", [])
    if not isinstance(extensions, list):
        reasons.append("malformed_extensions")
    else:
        unsupported = []
        for entry in extensions:
            if not isinstance(entry, dict):
                unsupported.append("unknown")
            elif entry.get("extension") != "immutableOwner":
                unsupported.append(str(entry.get("extension", "unknown")))
        if unsupported:
            reasons.append("unsupported_extensions:" + ",".join(sorted(set(unsupported)))[:160])

    return sorted(set(reasons)) or ["no_diagnostic_rejection_found"]


def _verified_account(item: dict, account: dict, *, burn: bool) -> None:
    """Check parsed live account against the exact manifest; no token transfers."""
    try:
        info = account["data"]["parsed"]["info"]
        raw = info["tokenAmount"]
        owner = Pubkey.from_string(WALLET)
        mint = Pubkey.from_string(item["mint"])
        program = Pubkey.from_string(item["program"])
        ata, _ = Pubkey.find_program_address(
            [bytes(owner), bytes(program), bytes(mint)], Pubkey.from_string(ASSOCIATED_TOKEN_PROGRAM)
        )
        amount = int(item["amount"])
        if (str(mint) == SOL_MINT or str(ata) != item["address"] or str(program) not in (TOKEN_PROGRAM,TOKEN_2022_PROGRAM)
                or account["owner"] != str(program) or account.get("executable") is not False
                or account["data"]["parsed"]["type"] != "account"
                or info["owner"] != WALLET or info["mint"] != str(mint)
                or info.get("state") != "initialized" or info.get("isNative") is not False
                or info.get("delegate") is not None or info.get("closeAuthority") not in (None,WALLET)
                or raw["amount"] != str(amount) or raw["decimals"] != item["decimals"]
                or type(item["decimals"]) is not int or not 0 <= item["decimals"] <= 18
                or type(account["lamports"]) is not int or account["lamports"] != item["rent"]
                or account["lamports"] <= 0
                or any(e.get("extension") != "immutableOwner" for e in info.get("extensions",[]))
                or (burn and (amount <= 0 or not item.get("position_id")
                              or Decimal(item["quantity"])*10**item["decimals"] != amount))
                or (not burn and amount != 0)
                or amount >= 2**64):
            raise ValueError("account_mismatch")
    except (KeyError, TypeError, ValueError, ArithmeticError, AttributeError) as exc:
        raise ReclaimRejected("account_changed_or_unsupported") from exc


async def _verify_no_liquid_route(item: dict) -> None:
    """Only the exact approved, near-zero SOL Pump reserve; any uncertainty blocks burn."""
    state = await _get_pump_curve_state(item["mint"], force_refresh=True)
    if (not isinstance(state,dict) or state.get("complete") is not False
            or state.get("quote_mint") not in ("11111111111111111111111111111111",SOL_MINT)
            or type(state.get("real_quote_reserves")) is not int
            or not 0 <= state["real_quote_reserves"] < 5000):
        raise ReclaimRejected("burn_reserves_recovered_or_unverified")
    async with ClientSession(timeout=ClientTimeout(total=8,connect=3)) as session:
        async with session.get("https://api.dexscreener.com/tokens/v1/solana/"+item["mint"]) as response:
            if response.status != 200 or await response.json(content_type=None) != []:
                raise ReclaimRejected("burn_dex_market_found_or_unverified")


def _instructions(items: list[dict], *, burn: bool) -> list[Instruction]:
    owner = Pubkey.from_string(WALLET)
    if not 1 <= len(items) <= MAX_BATCH or (burn and len(items)!=1):
        raise ReclaimRejected("invalid_batch_size")
    if len({i["address"] for i in items})!=len(items):
        raise ReclaimRejected("duplicate_account")
    result=[]
    for item in items:
        token_account=Pubkey.from_string(item["address"]);mint=Pubkey.from_string(item["mint"])
        program=Pubkey.from_string(item["program"])
        if burn:
            # BurnChecked then CloseAccount in the SAME transaction: either
            # both succeed or neither does. Never close a nonempty account alone.
            result.append(Instruction(program,bytes([15])+int(item["amount"]).to_bytes(8,"little")+bytes([item["decimals"]]),
                [AccountMeta(token_account,False,True),AccountMeta(mint,False,True),AccountMeta(owner,True,False)]))
        result.append(Instruction(program,bytes([9]),
            [AccountMeta(token_account,False,True),AccountMeta(owner,False,True),AccountMeta(owner,True,False)]))
    return result


async def _accounts(items):
    # This is the second, per-batch account verification used immediately
    # before signing. Keep it on the same resilient read-only RPC pool as the
    # Rent preview; do not fall back to the legacy single-provider withdrawal RPC.
    try:
        from sniper_execution import _solana_rpc_call
        result = await _solana_rpc_call(
            "getMultipleAccounts",
            [[i["address"] for i in items],
             {"encoding": "jsonParsed", "commitment": "confirmed"}],
        )
    except Exception as exc:
        log.warning("Rent account recheck RPC exhausted type=%s",
                    type(exc).__name__)
        raise ReclaimRejected(
            "rent_account_snapshot_rpc_unavailable:" + type(exc).__name__
        ) from exc
    values=result.get("value") if isinstance(result,dict) else None
    if not isinstance(values,list) or len(values)!=len(items):
        raise ReclaimRejected("account_snapshot_unavailable")
    return values


async def _db(req,action,batch=None,**kwargs):
    payload={"p_action":action}
    if batch is not None:payload["p_batch"]=int(batch["batch_no"])
    payload.update({"p_"+k:v for k,v in kwargs.items()})
    return await req("POST",RPC,payload=payload)


async def _reconcile(batch,req):
    sig=batch["signature"];items=batch["items"]
    if not isinstance(sig,str) or not sig:return False
    result=await _rpc("getSignatureStatuses",[[sig],{"searchTransactionHistory":True}])
    values=result.get("value") if isinstance(result,dict) else None
    status=values[0] if isinstance(values,list) and values else None
    if not isinstance(status,dict):
        # The original transaction used a recent blockhash (not a durable nonce).
        # Match the database's 20-minute abandon_expired guard. Require BOTH
        # signature-history lookups to remain absent and every manifest account
        # to match exactly before releasing the signed intent. Never infer expiry
        # from DB expiry.
        try:
            signed_at=datetime.fromisoformat(str(batch["updated_at"]).replace("Z","+00:00"))
            age=(datetime.now(timezone.utc)-signed_at).total_seconds()
            if age < 1200:
                return False
            tx_probe=await _rpc("getTransaction",[sig,{"encoding":"json","commitment":"confirmed","maxSupportedTransactionVersion":0}])
            if tx_probe is not None:
                return False
            accounts=await _accounts(items)
            if len(accounts)!=len(items) or any(a is None for a in accounts):
                return False
            for item,account in zip(items,accounts):
                _verified_account(item,account,burn=(batch.get("kind")=="burn"))
            released=await _db(req,"abandon_expired",batch,signature=sig)
            if isinstance(released,dict) and released.get("ok") is True:
                log.warning("Expired rent intent safely released batch=%s after %.0f seconds; account snapshot unchanged",batch["batch_no"],age)
                return True
            log.warning("Expired rent intent still locked batch=%s age=%.0f seconds; database guard has not released it",batch["batch_no"],age)
        except Exception as exc:
            log.warning("Expired rent intent remains locked batch=%s reason=%s",batch.get("batch_no"),type(exc).__name__)
        return False
    if status.get("confirmationStatus") not in ("confirmed","finalized"):
        return False
    if status.get("err") is not None:
        await _db(req,"fail",batch,signature=sig,error="confirmed_chain_failure")
        return False
    tx=await _rpc("getTransaction",[sig,{"encoding":"json","commitment":"confirmed","maxSupportedTransactionVersion":0}])
    if not isinstance(tx,dict) or not isinstance(tx.get("slot"),int):return False
    delta=wallet_transaction_delta(tx,WALLET,sig,tx["slot"])
    if delta.failed or delta.delta_lamports+delta.fee_lamports!=sum(int(i["rent"]) for i in items) or delta.delta_lamports<=0:
        log.error("Rent reclamation wallet delta requires manual reconciliation, batch=%s",batch["batch_no"])
        return False
    if any(a is not None for a in await _accounts(items)):
        return False
    res=await _db(req,"confirm",batch,signature=sig,fee=delta.fee_lamports,net=delta.delta_lamports)
    if not isinstance(res,dict) or res.get("ok") is not True:return False
    log.info("Approved rent batch confirmed batch=%s accounts=%s net_lamports=%s",batch["batch_no"],len(items),delta.delta_lamports)
    return True


async def _process_new(batch,req):
    items=batch.get("items")
    burn=batch.get("kind")=="burn"
    if not isinstance(items,list) or not 1<=len(items)<=MAX_BATCH or batch.get("kind") not in ("close","burn"):
        raise ReclaimRejected("invalid_manifest")
    validated=await _db(req,"validate",batch)
    if not isinstance(validated,dict) or validated.get("ok") is not True:
        raise ReclaimRejected("ledger_protection")
    for item,account in zip(items,await _accounts(items)):
        _verified_account(item,account,burn=burn)
        if burn:await _verify_no_liquid_route(item)
    wallet=await req("POST","rpc/sniper_wallet_get",payload={"p_telegram_id":int(batch["telegram_id"])})
    if (not isinstance(wallet,dict) or wallet.get("walletId")!=str(batch["wallet_id"]) or wallet.get("publicKey")!=WALLET
            or wallet.get("status")!="active" or wallet.get("custodyMode")!="managed"):
        raise ReclaimRejected("managed_wallet_mismatch")
    blockhash_result=await _rpc("getLatestBlockhash",[{"commitment":"confirmed"}])
    blockhash=Hash.from_string(blockhash_result["value"]["blockhash"])
    instructions=_instructions(items,burn=burn)
    message=Message.new_with_blockhash(instructions,Pubkey.from_string(WALLET),blockhash)
    fee_result=await _rpc("getFeeForMessage",[base64.b64encode(bytes(message)).decode("ascii"),{"commitment":"confirmed"}])
    fee=fee_result.get("value") if isinstance(fee_result,dict) else None
    if type(fee) is not int or not 0<fee<=MAX_FEE or sum(int(x["rent"]) for x in items)<=fee:
        raise ReclaimRejected("fee_exceeds_limit")
    balance=await _rpc("getBalance",[WALLET,{"commitment":"confirmed"}])
    if not isinstance(balance,dict) or type(balance.get("value")) is not int or balance["value"]<fee+5000000:
        raise ReclaimRejected("fee_reserve_unavailable")
    # Secret remains in runtime; never sent to logs, database job, or browser.
    secret=await req("POST","rpc/sniper_wallet_secret",payload={"p_telegram_id":int(batch["telegram_id"])})
    key=Keypair.from_base58_string(secret)
    if str(key.pubkey())!=WALLET:raise ReclaimRejected("wallet_signer_mismatch")
    tx=Transaction.new_signed_with_payer(instructions,key.pubkey(),[key],blockhash)
    raw=bytes(tx);sig=str(tx.signatures[0]); del secret,key
    if len(raw)>1232:raise ReclaimRejected("transaction_too_large")
    encoded=base64.b64encode(raw).decode("ascii")
    simulation=await _rpc("simulateTransaction",[encoded,{"encoding":"base64","sigVerify":True,"commitment":"confirmed"}])
    val=simulation.get("value") if isinstance(simulation,dict) else None
    if not isinstance(val,dict) or val.get("err") is not None:raise ReclaimRejected("simulation_failed")
    if burn:await _verify_no_liquid_route(items[0])
    stage=await _db(req,"sign",batch,signature=sig)
    if not isinstance(stage,dict) or stage.get("ok") is not True:
        raise ReclaimRejected("ledger_changed_before_broadcast")
    # Persisted signature BEFORE the one allowed send, including failure/timeout.
    batch["signature"]=sig;batch["status"]="signed"
    try:
        sent=await _rpc("sendTransaction",[encoded,{"encoding":"base64","preflightCommitment":"confirmed","maxRetries":2}],timeout_seconds=20)
        if sent!=sig:log.warning("Rent batch broadcast result uncertain batch=%s",batch["batch_no"])
    except Exception:
        log.warning("Rent batch broadcast uncertain batch=%s; signature retained",batch["batch_no"])
    for _ in range(12):
        await asyncio.sleep(1)
        if await _reconcile(batch,req):return True
    return False


async def run_approved_reclaim(req):
    """One-off server job; no requesting client or arbitrary wallet argument."""
    await asyncio.sleep(8)
    while True:
        try:
            batch=await _db(req,"next")
            if batch is None:
                return
            if not isinstance(batch,dict):return
            _verify_approved(batch)
            if batch.get("status")=="signed":
                if not await _reconcile(batch,req):
                    log.warning("Rent reclamation awaiting prior signature; no new transaction")
                    await asyncio.sleep(15)
                    continue
            elif batch.get("status")=="claimed" and batch.get("new_claim") is True:
                try:
                    if not await _process_new(batch,req):
                        await asyncio.sleep(10)
                        continue
                except ReclaimRejected as exc:
                    # Only pre-sign refusals can be skipped; uncertain writes
                    # or submitted transactions remain locked in the DB.
                    if batch.get("status")=="signed":raise
                    await _db(req,"skip",batch,error=str(exc))
                    log.info("Rent batch skipped batch=%s reason=%s",batch["batch_no"],str(exc))
                except Exception:
                    log.warning("Rent reclamation interrupted before/after signature; job stays locked")
                    return
            else:
                log.warning("Rent reclamation has an interrupted claim; manual verification required")
                return
            await asyncio.sleep(1.5)
        except asyncio.CancelledError:raise
        except Exception as exc:
            log.warning("Rent reclamation stopped (%s); no automatic retry",type(exc).__name__)
            return
