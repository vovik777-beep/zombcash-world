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

def test_combined_confirmation_rechecks_quote_and_sends_only_one_mock_transaction(monkeypatch):
    position=str(uuid.uuid4())
    plan=[{"address":A,"close":True,"rent":2039280}]
    quote={"rentLamports":2039280,"closeAccounts":1,"rentQuoteId":"approved","netRentLamports":2034280}
    sent=[]; updates=[]; response_state={"bad_claim":False,"bad_finalize":False}
    async def rpc(method,args,**kwargs):
        if method=="getTokenAccountsByOwner": return {"value":[row(A,1000000)]}
        if method=="sendTransaction": sent.append(args); return "sig"
        if method=="getSignatureStatuses": return {"value":[{"err":None,"confirmationStatus":"confirmed"}]}
        raise AssertionError(method)
    async def wallet_rpc(method,args): return {}
    mod=types.ModuleType("sniper_wallet_withdrawal")
    mod._rpc=wallet_rpc
    mod._token_accounts_result=lambda *args:([{}],1000000,6,PROGRAM)
    monkeypatch.setitem(sys.modules,mod.__name__,mod)
    async def check(*args): return None
    async def build(*args,**kwargs):
        assert kwargs["reclaim_rent"] is True
        return b"mock","sig",1000000,6,5000,quote,plan
    async def receipt(*args): return {"rentRefundVerified":True,"netRefundLamports":2034280}
    async def db(method,name,payload):
        if name.endswith("wallet_get"): return {"status":"active","custodyMode":"managed","publicKey":OWNER,"walletId":"mock"}
        if name.endswith("live_parked_positions"): return [{"position_id":position,"telegram_id":1,"wallet_id":"mock","position_status":"parked","quantity":"1","mint":MINT}]
        if name.endswith("wallet_secret"): return "mock-only"
        if name.endswith("burn_claim"): updates.append("claimed"); return {"claimed":True,"wallet_id":"other" if response_state["bad_claim"] else "mock","position_id":position,"mint":MINT,"telegram_id":1,"request_id":payload["p_request_id"]}
        if name.endswith("burn_update"): updates.append(payload["p_status"]); return {}
        if name.endswith("burn_finalize"): updates.append("finalized"); return {} if response_state["bad_finalize"] else {"status":"confirmed","request_id":payload["p_request_id"],"position_id":position,"signature":payload["p_signature"]}
        raise AssertionError(name)
    ns=load_functions("handle_parked_burn",PUBKEY_RE=re.compile("[1-9A-HJ-NP-Za-km-z]{32,44}"),
        _rpc=rpc,_preflight_no_safe_sell=check,_build_signed_burn=build,_verified_rent_receipt=receipt,
        _token_amount=lambda raw,dec:str(Decimal(raw)/(10**dec)))
    run=ns["handle_parked_burn"]
    approved={"confirmation":"BURN PARKED TOKEN","reclaimRent":True,"confirmRentReclaim":True,
        "expectedRentQuote":"approved","expectedQuantity":"1","expectedFeeLamports":5000,
        "requestId":str(uuid.uuid4()),"positionId":position}
    for change,error in [({"confirmRentReclaim":False},"explicit_burn_refund_quote_required"),
                         ({"expectedRentQuote":"stale"},"burn_refund_changed_repeat_preview"),
                         ({"expectedFeeLamports":6000},"burn_fee_changed_repeat_preview")]:
        try: asyncio.run(run(1,{**approved,**change},db))
        except BurnError as exc: assert exc.code==error
        else: raise AssertionError("invalid approval accepted")
        assert not sent and not updates
    result=asyncio.run(run(1,approved,db))
    assert result["status"]=="confirmed" and result["netRefundLamports"]==2034280 and len(sent)==1
    assert updates==["claimed","broadcasting","submitted","finalized"]
    # A mismatched claim must stop before any transaction is broadcast.
    sent.clear(); updates.clear(); response_state["bad_claim"]=True
    try: asyncio.run(run(1,approved,db))
    except BurnError as exc: assert exc.code=="parked_burn_claim_identity_mismatch"
    else: raise AssertionError("foreign claim accepted")
    assert not sent and updates==["claimed"]
    # Chain confirmation alone is not ledger confirmation.
    sent.clear(); updates.clear(); response_state["bad_claim"]=False; response_state["bad_finalize"]=True
    result=asyncio.run(run(1,approved,db))
    assert result["status"]=="confirmed_pending_reconciliation" and result["ok"] is False
    assert "netRefundLamports" not in result and len(sent)==1
    assert updates==["claimed","broadcasting","submitted","finalized"]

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

def test_external_burn_requires_conclusive_route_and_exact_positive_quote(monkeypatch):
    proof={"mint":MINT,"origin":"external_transfer","evidenceHead":"7"*88,"evidenceAccount":A}
    plan=[{"address":A,"close":True,"rent":754475}]
    quote={"rentQuoteId":"approved","rentLamports":754475,"closeAccounts":1,"netRentLamports":749475}
    calls=[]; state={"route":None,"changed":False,"net":True}
    async def target(*args,**kwargs):
        calls.append("evidence")
        if kwargs.get("proof") and state["changed"]: raise BurnError("external_burn_evidence_changed")
        return {"mint":MINT,"quantity":"1","_proof":proof}
    async def check(*args):
        if state["route"]: raise BurnError(state["route"])
    async def rpc(method,args,**kwargs):
        calls.append(method)
        if method=="getTokenAccountsByOwner":return {}
        if method=="sendTransaction":return "sig"
        if method=="getSignatureStatuses":return {"value":[{"err":None,"confirmationStatus":"confirmed"}]}
        raise AssertionError(method)
    async def build(*args,**kwargs):
        calls.append(("build",args[1]))
        return b"mock","sig",1000000,6,5000,quote if state["net"] else {**quote,"netRentLamports":0},plan
    async def receipt(*args):return {"rentRefundVerified":True,"netRefundLamports":749475}
    mod=types.ModuleType("sniper_wallet_withdrawal")
    mod._token_accounts_result=lambda *a:([{"address":A}],1000000,6,PROGRAM)
    monkeypatch.setitem(sys.modules,mod.__name__,mod)
    async def db(method,path,payload):
        calls.append(path)
        if path.endswith("wallet_get"):return {"status":"active","custodyMode":"managed","publicKey":OWNER,"walletId":"wallet"}
        if path.endswith("wallet_secret"):return "fake"
        if path.endswith("external_burn_claim"):
            assert payload["p_evidence_head"]==proof["evidenceHead"] and "p_position_id" not in payload
            return {"claimed":True,"wallet_id":"wallet","position_id":None,"mint":MINT,"telegram_id":1,"request_id":payload["p_request_id"]}
        if path.endswith("burn_finalize"):return {"status":"confirmed","request_id":payload["p_request_id"],"position_id":None,"signature":"sig"}
        if path.endswith("burn_update"):return {}
        raise AssertionError(path)
    ns=load_functions("handle_parked_burn","handle_parked_burn_preflight",PUBKEY_RE=re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$"),
        _external_burn_target=target,_rpc=rpc,_preflight_no_safe_sell=check,_build_signed_burn=build,_verified_rent_receipt=receipt,
        _token_accounts_result=mod._token_accounts_result,_token_amount=lambda r,d:str(Decimal(r).scaleb(-d)))
    base={"mint":MINT,"assetOrigin":"external_transfer","reclaimRent":True}
    approved={**base,"confirmation":"BURN EXTERNAL TOKEN","requestId":str(uuid.uuid4()),"confirmRentReclaim":True,
              "expectedRentQuote":"approved","expectedQuantity":"1","expectedFeeLamports":5000}
    preview=asyncio.run(ns["handle_parked_burn_preflight"](1,base,db))
    assert preview["status"]=="burn_ready" and ("build",None) in calls
    assert "rpc/sniper_wallet_secret" not in calls and "sendTransaction" not in calls
    for update,code in [({"route":"safe_sell_route_available"},"safe_sell_route_available"),
                        ({"route":"sell_route_check_inconclusive:timeout"},"sell_route_check_inconclusive:timeout"),
                        ({"changed":True},"external_burn_evidence_changed"),
                        ({"net":False},"external_burn_no_safe_rent_reclaim")]:
        old=state.copy();state.update(update);calls.clear()
        try: asyncio.run(ns["handle_parked_burn"](1,approved,db))
        except BurnError as exc:assert exc.code==code
        else:raise AssertionError("unsafe burn accepted")
        assert "rpc/sniper_wallet_external_burn_claim" not in calls and "sendTransaction" not in calls
        state.update(old)
    calls.clear()
    result=asyncio.run(ns["handle_parked_burn"](1,approved,db))
    assert result["status"]=="confirmed" and result["netRefundLamports"]==749475
    assert calls.count("sendTransaction")==1
    assert calls.index("rpc/sniper_wallet_external_burn_claim")<calls.index("sendTransaction")
