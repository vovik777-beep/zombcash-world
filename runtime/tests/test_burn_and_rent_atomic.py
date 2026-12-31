"""Isolated deterministic test: no wallet secret, network, signature or broadcast."""
import ast
import asyncio
import base64
import hashlib
import json
import re
import sys
import types
import uuid
from decimal import Decimal, InvalidOperation
from pathlib import Path

SOURCE=Path(__file__).parents[1]/"sniper_wallet_burn.py"
OWNER="2"*32
MINT="3"*32
PROGRAM="4"*32
A="5"*32
B="6"*32

class BurnError(RuntimeError):
    def __init__(self, code): self.code=code; super().__init__(code)

class WithdrawalError(BurnError): pass

def row(address, amount, rent=2039280, **kwargs):
    info={"state":"initialized","owner":OWNER,"mint":MINT,"isNative":False,
          "tokenAmount":{"amount":str(amount),"decimals":6},**kwargs}
    return {"pubkey":address,"account":{"owner":PROGRAM,"lamports":rent,"data":{"parsed":{"info":info}}}}

def load_functions(*names, **override):
    nodes=[n for n in ast.parse(SOURCE.read_text()).body if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)) and n.name in names]
    ns={**globals(),**override}
    exec(compile(ast.Module(body=nodes,type_ignores=[]),"<burn-mock>","exec"),ns)
    return ns

def test_close_only_source_fully_burned_and_owner_authority():
    ns=load_functions("_burn_plan","_rent_quote")
    acct=[{"address":A,"amount":100},{"address":B,"amount":200}]
    snapshot={"value":[row(A,100),row(B,200)]}
    plan=ns["_burn_plan"](acct,snapshot,OWNER,MINT,PROGRAM,150,True)
    assert plan==[{"address":A,"amount":100,"close":True,"rent":2039280},
                  {"address":B,"amount":50,"close":False,"rent":0}]
    quote=ns["_rent_quote"](OWNER,MINT,PROGRAM,6,plan,5000)
    assert quote["rentLamports"]==2039280 and quote["netRentLamports"]==2034280
    assert quote["closeAccounts"]==1
    assert quote["rentQuoteId"]!=ns["_rent_quote"](OWNER,MINT,PROGRAM,6,plan,6000)["rentQuoteId"]
    assert quote["rentQuoteId"]!=ns["_rent_quote"](OWNER,MINT,PROGRAM,6,plan,5000+1)["rentQuoteId"]
    # Never close a source with residual balance, a foreign close authority, a native
    # account, unknown rent metadata, or an already-empty unrelated token account.
    for kwargs in ({"closeAuthority":B},{"isNative":True},{"isNative":None}):
        result=ns["_burn_plan"]([acct[0]],{"value":[row(A,100,**kwargs)]},OWNER,MINT,PROGRAM,100,True)
        assert result[0]["close"] is False
    result=ns["_burn_plan"]([acct[0]],{"value":[row(A,100,rent=None),row(B,0)]},OWNER,MINT,PROGRAM,100,True)
    assert len(result)==1 and not result[0]["close"]
    assert not ns["_burn_plan"]([acct[0]],snapshot,OWNER,MINT,PROGRAM,100,False)[0]["close"]

def test_atomic_instruction_order_and_wallet_destination():
    # Exercise actual builder with fake instructions/transaction serialization and RPC.
    class Pubkey:
        @staticmethod
        def from_string(v): return v
    class Keypair:
        @staticmethod
        def from_base58_string(_): return Keypair()
        def pubkey(self): return OWNER
    class Hash:
        @staticmethod
        def from_string(v): return v
    class Message:
        @staticmethod
        def new_with_blockhash(instructions, owner, blockhash):
            assert owner==OWNER
            captured.extend(instructions)
            return Message()
        def __bytes__(self): return b"mock-message"
    class Transaction:
        @staticmethod
        def new_unsigned(message):
            return Transaction()
        def sign(self, signers, blockhash):
            self.signatures=["7"*88]
        def __bytes__(self): return b"mock-tx"
        message=Message()
        signatures=[]
    captured=[]; rpc_calls=[]; snapshot={"value":[row(A,100),row(B,200)]}
    async def rpc(method, params):
        rpc_calls.append(method)
        if method=="simulateTransaction": assert params[1]["sigVerify"] is False
        return {"getTokenAccountsByOwner":snapshot, "getLatestBlockhash":{"value":{"blockhash":"mock"}},
            "getFeeForMessage":{"value":5000}, "getBalance":{"value":50000000},
            "simulateTransaction":{"value":{"err":None}}}[method]
    ns=load_functions("_burn_plan","_rent_quote","_build_signed_burn",
        Pubkey=Pubkey,Keypair=Keypair,Hash=Hash,Transaction=Transaction,Message=Message,
        Instruction=lambda program,data,metas:(program,data,metas),
        _account_meta=lambda key,signer,writable:(key,signer,writable),
        _rpc=rpc,_token_accounts_result=lambda *a:([{"address":A,"amount":100},{"address":B,"amount":200}],300,6,PROGRAM),
        TOKEN_PROGRAM=PROGRAM,TOKEN_2022_PROGRAM="8"*32,SIGNATURE_RE=re.compile(r"^[1-9A-HJ-NP-Za-km-z]{80,100}$"))
    out=asyncio.run(ns["_build_signed_burn"](OWNER,"fake",MINT,Decimal("0.000300"),True))
    assert [i[1][0] for i in captured]==[15,9,15,9]
    for i,address in zip(captured[1::2],[A,B]):
        assert i[2]==[(address,False,True),(OWNER,False,True),(OWNER,True,False)]
    assert out[5]["rentLamports"]==4078560 and out[5]["closeAccounts"]==2
    assert rpc_calls.count("simulateTransaction")==1 and "sendTransaction" not in rpc_calls
    preview=asyncio.run(ns["_build_signed_burn"](OWNER,None,MINT,Decimal("0.000300"),True))
    assert preview[1]=="" and "sendTransaction" not in rpc_calls
    # A failed close simulation must not silently submit a burn-only transaction.
    async def fail_sim(method, params):
        if method=="simulateTransaction": return {"value":{"err":"withheld fee"}}
        return await rpc(method,params)
    ns["_rpc"]=fail_sim
    try: asyncio.run(ns["_build_signed_burn"](OWNER,"fake",MINT,Decimal("0.000300"),True))
    except BurnError as exc: assert exc.code=="burn_and_close_simulation_failed"
    else: raise AssertionError("failed atomic simulation accepted")

def test_receipt_reconciles_native_sol_from_confirmed_metadata():
    quote={"rentLamports":2039280,"closeAccounts":1}
    plan=[{"address":A,"close":True,"rent":2039280}]
    tx={"meta":{"err":None,"fee":5000,"preBalances":[10000000,2039280],"postBalances":[12034280,0]},
        "transaction":{"signatures":["sig"],"message":{"accountKeys":[OWNER,A]}}}
    async def rpc(method, args):
        assert method=="getTransaction"
        return tx
    ns=load_functions("_verified_rent_receipt",_rpc=rpc)
    r=asyncio.run(ns["_verified_rent_receipt"]("sig",OWNER,plan,quote))
    assert r["rentRefundVerified"] and r["rentRefundLamports"]==2039280 and r["netRefundLamports"]==2034280
    tx["meta"]["postBalances"][1]=1
    r=asyncio.run(ns["_verified_rent_receipt"]("sig",OWNER,plan,quote))
    assert not r["rentRefundVerified"] and "rentRefundLamports" not in r


def test_combined_confirmation_rejects_all_token_burns():
    source=(ROOT/"sniper_wallet_burn.py").read_text()
    node=next(n for n in ast.parse(source).body if isinstance(n,ast.AsyncFunctionDef) and n.name=="handle_parked_burn")
    class BurnError(RuntimeError):
        def __init__(self,code): self.code=code
    ns={"BurnError":BurnError}
    exec(compile(ast.Module(body=[node],type_ignores=[]),"<burn>","exec"),ns)
    async def db(*args,**kwargs):
        raise AssertionError("BURN must be blocked before any wallet or ledger lookup")
    try:
        asyncio.run(ns["handle_parked_burn"](1,{"confirmation":"BURN PARKED TOKEN"},db))
    except BurnError as exc:
        assert exc.code=="nonzero_token_burn_disabled_asset_preservation_policy"
    else:
        raise AssertionError("non-zero token BURN was accepted")

def test_external_evidence_checks_exact_account_and_latest_signature():
    head="7"*88
    proof={"mint":MINT,"origin":"external_transfer","burnPending":False,"evidenceRaw":"100","evidenceDecimals":6,"evidenceAccount":A,"evidenceHead":head}
    state={"amount":100,"head":head}
    async def rpc(method,params):
        if method=="getTokenAccountsByOwner": return {}
        assert method=="getSignaturesForAddress" and params[0]==A
        return [{"err":None,"signature":state["head"]}]
    async def db(method,path,payload):
        assert path=="rpc/sniper_wallet_asset_origins"
        return [proof]
    ns=load_functions("_external_burn_target", PUBKEY_RE=re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$"),
        SIGNATURE_RE=re.compile(r"^[1-9A-HJ-NP-Za-km-z]{80,100}$"),_rpc=rpc,
        _token_accounts_result=lambda *a:([{"address":A}],state["amount"],6,PROGRAM))
    def check():
        return asyncio.run(ns["_external_burn_target"](1,{"mint":MINT},db,{"walletId":"wallet","publicKey":OWNER}))
    assert check()["quantity"]=="0.000100"
    for changes in ({"amount":101},{"head":"8"*88}):
        old=state.copy();state.update(changes)
        try: check()
        except BurnError as exc: assert exc.code=="external_burn_evidence_changed"
        else: raise AssertionError("changed evidence accepted")
        state.update(old)
    proof["origin"]="recovery_buy"
    try: check()
    except BurnError as exc: assert exc.code=="external_burn_provenance_unavailable"
    else: raise AssertionError("recovery purchase authorized for burn")


def test_external_burn_is_disabled_before_external_provenance_or_signing():
    source=(ROOT/"sniper_wallet_burn.py").read_text()
    nodes=[n for n in ast.parse(source).body if isinstance(n,ast.AsyncFunctionDef)
           and n.name in ("handle_parked_burn","handle_parked_burn_preflight")]
    class BurnError(RuntimeError):
        def __init__(self,code): self.code=code
    ns={"BurnError":BurnError}
    exec(compile(ast.Module(body=nodes,type_ignores=[]),"<burn>","exec"),ns)
    async def db(*args,**kwargs):
        raise AssertionError("BURN must be blocked before external provenance or wallet lookup")
    for name in ("handle_parked_burn","handle_parked_burn_preflight"):
        try:
            asyncio.run(ns[name](1,{"mint":"mint","assetOrigin":"external_transfer"},db))
        except BurnError as exc:
            assert exc.code=="nonzero_token_burn_disabled_asset_preservation_policy"
        else:
            raise AssertionError("external token BURN was accepted")

