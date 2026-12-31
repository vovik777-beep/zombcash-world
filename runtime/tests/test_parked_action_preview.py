"""No live transactions: exercise parked transfer preview using mocked helpers."""
import ast
import asyncio
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re
import uuid

ROOT=Path(__file__).parents[1]

class WithdrawalError(RuntimeError):
    def __init__(self, code):
        self.code=code
        super().__init__(code)

def test_transfer_preview_checks_exact_amount_and_never_claims_or_sends():
    source=(ROOT/"sniper_wallet_withdrawal.py").read_text()
    node=next(n for n in ast.parse(source).body if isinstance(n,ast.AsyncFunctionDef) and n.name=="handle_withdrawal")
    mint="3"*32
    source_key="2"*32
    destination="4"*32
    pid=str(uuid.uuid4())
    calls=[]
    chain_raw=1000000
    async def db(method,path,payload):
        calls.append(path)
        answers={
            "rpc/sniper_wallet_withdrawal_config_get":{"enabled":True,"source_wallet":source_key,"destination":destination,"sol_reserve_lamports":5000000},
            "rpc/sniper_wallet_get":{"status":"active","custodyMode":"managed","publicKey":source_key,"walletId":"wallet"},
            "rpc/sniper_user_settings_get":{"mode":"live","enabled":False,"live_armed":False},
            "rpc/sniper_live_parked_positions":[{"position_id":pid,"mint":mint,"position_status":"parked","quantity":"1"}],
            "rpc/sniper_wallet_burn_status":[],
            "rpc/sniper_wallet_withdrawal_preflight":{"pending_orders":0},
            "rpc/sniper_wallet_secret":"dummy-test-secret",
        }
        assert path in answers, f"unexpected DB write: {path}"
        return answers[path]
    async def rpc(method,params):
        calls.append(method)
        assert method=="getTokenAccountsByOwner"
        return {}
    def parse(*args): return ([{}],chain_raw,6,"test-program")
    async def build(*args, **kwargs): return (b"simulation only","signature",chain_raw,5000)
    ns={"uuid":uuid,"Decimal":Decimal,"InvalidOperation":InvalidOperation,"WithdrawalError":WithdrawalError,
        "PUBKEY_RE":re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$"),"_rpc":rpc,"_token_accounts_result":parse,
        "_build_signed_withdrawal":build}
    exec(compile(ast.Module(body=[node],type_ignores=[]),"<withdrawal>","exec"),ns)
    payload={"kind":"token","mint":mint,"positionId":pid}
    result=asyncio.run(ns["handle_withdrawal"](1,payload,db,preview=True))
    assert result["status"]=="transfer_ready" and result["broadcasted"] is False
    assert result["amountRaw"]=="1000000" and result["destination"]==destination
    chain_raw=2000000
    try:
        asyncio.run(ns["handle_withdrawal"](1,payload,db,preview=True))
        assert False, "surplus must block parked transfer"
    except WithdrawalError as exc:
        assert exc.code=="parked_transfer_requires_exact_chain_balance"
    chain_raw=1000000
    try:
        asyncio.run(ns["handle_withdrawal"](1,{**payload,"confirmation":"WITHDRAW ASSET","requestId":str(uuid.uuid4()),"expectedAmountRaw":"1000000","expectedDestination":"5"*32},db))
        assert False, "changed destination must block before claim"
    except WithdrawalError as exc:
        assert exc.code=="parked_transfer_changed_repeat_preview"
    assert "sendTransaction" not in calls and all("claim" not in c for c in calls)

def test_parked_sell_never_reports_no_broadcast_after_chunk_submission():
    source=(ROOT/"api_server.py").read_text()
    sell=source.split("async def sniper_wallet_parked_sell(request):",1)[1].split("async def sniper_live_manual_close",1)[0]
    assert "submission_started = True" in sell
    assert "if submission_started:" in sell and '"status":"unknown"' in sell
    assert "if orders:" in sell and '"status":"partial"' in sell
    assert "expectedQuantity" in sell
    assert "confirmed_balance_below_tracked_parked_quantity" in sell

def test_transfer_claim_and_confirmation_are_atomic_and_private():
    migration=(ROOT/"supabase"/"migrations"/"20261221120429_sniper_parked_transfer_exact_finalize.sql").read_text()
    assert "parked_position_id=p_position_id" in migration
    assert "v_position.quantity*power(10::numeric,p_decimals)<>p_amount_raw" in migration
    assert "new.signature is distinct from old.signature" in migration
    assert "p.quantity*power(10::numeric,new.parked_token_decimals)=new.amount_raw" in migration
    assert "manual_token_transfer_confirmed" in migration
    assert "parked_transfer_in_progress_for_mint" in migration
    assert "from public,anon,authenticated" in migration
    assert "to service_role" in migration

def test_burn_market_unknown_requires_explicit_acknowledgement_and_never_sends_preview():
    source=(ROOT/"sniper_wallet_burn.py").read_text()
    node=next(n for n in ast.parse(source).body if isinstance(n,ast.AsyncFunctionDef) and n.name=="handle_parked_burn_preflight")
    class BurnError(RuntimeError):
        def __init__(self,code): self.code=code; super().__init__(code)
    mint="3"*32
    pid=str(uuid.uuid4())
    state={"reason":"sell_route_check_inconclusive:jupiter:timeout"}
    calls=[]
    async def db(method,path,payload):
        calls.append(path)
        return {"rpc/sniper_wallet_get":{"status":"active","custodyMode":"managed","publicKey":"2"*32,"walletId":"w"},
                "rpc/sniper_live_parked_positions":[{"position_id":pid,"telegram_id":1,"wallet_id":"w","position_status":"parked","quantity":"1","mint":mint}],
                "rpc/sniper_wallet_secret":"mock"}[path]
    async def rpc(method,params):
        assert method=="getTokenAccountsByOwner"
        return {}
    async def check(*args):
        if state["reason"]:
            raise BurnError(state["reason"])
    async def build(*args, **kwargs):
        assert args[1] is None
        calls.append("simulated")
        return b"mock","sig",1000000,6,5000,({"rentReclaimSupported":True,"rentQuoteId":"quote","rentLamports":2039280,"closeAccounts":1,"netRentLamports":2034280} if kwargs.get("reclaim_rent") else {}),[]
    ns={"uuid":uuid,"Decimal":Decimal,"InvalidOperation":InvalidOperation,
        "BurnError":BurnError,"WithdrawalError":WithdrawalError,"PUBKEY_RE":re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$"),
        "_rpc":rpc,"_token_accounts_result":lambda *a:([{}],1000000,6,"spl"),
        "_preflight_no_safe_sell":check,"_build_signed_burn":build,
        "_token_amount":lambda raw,decimals:str(Decimal(raw)/(10**decimals))}
    exec(compile(ast.Module(body=[node],type_ignores=[]),"<burn>","exec"),ns)
    preview=ns["handle_parked_burn_preflight"]
    normal=asyncio.run(preview(1,{"positionId":pid},db))
    assert normal["status"]=="check_inconclusive" and "simulated" not in calls
    reviewed=asyncio.run(preview(1,{"positionId":pid,"allowUnverifiedRoute":True},db))
    assert reviewed["status"]=="check_inconclusive" and "simulated" not in calls
    combined=asyncio.run(preview(1,{"positionId":pid,"allowUnverifiedRoute":True,"reclaimRent":True},db))
    assert combined["status"]=="check_inconclusive" and "simulated" not in calls
    state["reason"]=None
    verified=asyncio.run(preview(1,{"positionId":pid,"reclaimRent":True},db))
    assert verified["status"]=="burn_ready" and verified["routeUnverified"] is False
    assert verified["rentReclaimSupported"] is True and verified["rentLamports"]==2039280
    assert verified["feeLamports"]==5000 and verified["broadcasted"] is False
    state["reason"]="safe_sell_route_available"
    assert asyncio.run(preview(1,{"positionId":pid,"allowUnverifiedRoute":True},db))["status"]=="sell_available"
    assert all("claim" not in c and "send" not in c and "wallet_secret" not in c for c in calls)


def test_stale_burn_expiry_requires_two_independent_history_checks():
    burn=(ROOT/"sniper_wallet_burn.py").read_text()
    proof=burn.split("async def _old_burn_expiry_proven",1)[1].split("async def reconcile_burn_status",1)[0]
    for item in ("getSignatureStatuses","getTransaction","getTokenAccountsByOwner","getSignaturesForAddress","balance != raw","blockTime","verify(_rpc),verify(public_rpc)","all(result is True"):
        assert item in proof
    api=(ROOT/"api_server.py").read_text()
    sell=api.split("async def sniper_wallet_parked_sell(request):",1)[1].split("async def sniper_live_manual_close",1)[0]
    assert "client_order_id=request_id" in sell
    assert "reconcile_unknown_live_orders(_supabase_request,limit=20)" not in sell
    assert "range(1)" in sell
