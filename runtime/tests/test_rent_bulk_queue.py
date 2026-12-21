"""Pure mocked queue tests: no secrets, transaction signing, DB, or network."""
import ast
import asyncio
import time
import uuid
from pathlib import Path
SRC=Path(__file__).parents[1]/"sniper_wallet_rent.py"

class ReclaimRejected(RuntimeError): pass

def harness():
    owner="wallet-public"
    calls=[]
    data={"mode":"confirmed","fee":5000,"last":None}
    async def control(req,user,action,**kwargs):
        assert action=="status"
        return {"ok":True,"wallet_id":"wallet-id","public_key":owner,"request":None}
    async def accounts(items):
        return [{"ok":True} for _ in items]
    async def quote(items,wallet_id):
        fee=data["fee"];gross=sum(x["rent"] for x in items)
        return {"canExecute":True,"feeLamports":fee,"grossLamports":gross,"netLamports":gross-fee},(items,)
    async def execute(user,req,request_id,preview,bundle):
        items=bundle[0]
        calls.append((request_id,[x["address"] for x in items]))
        receipt={"requestId":request_id,"status":"signed" if data["mode"]=="pending" else "confirmed",
                 "accounts":len(items),"feeLamports":preview["feeLamports"],"netLamports":preview["netLamports"]}
        data["last"]=receipt
        return {"request":receipt}
    async def status(user,req):
        return {"request":data["last"]}
    ns={"time":time,"uuid":uuid,"asyncio":asyncio,"ReclaimRejected":ReclaimRejected,"MAX_BATCH":16,
        "BULK_PLAN_TTL":2700,"_BULK_PLANS":{},"WALLET":owner,"_control":control,"_is_active":lambda _:False,
        "_accounts":accounts,"_verified_account":lambda item,account,burn:None,
        "_quote_batch":quote,"_execute_close_bundle":execute,"rent_status":status}
    wanted={"_register_bulk_plan","_bulk_state","_advance_bulk","_rent_bulk_step"}
    nodes=[n for n in ast.parse(SRC.read_text()).body if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)) and n.name in wanted]
    exec(compile(ast.Module(body=nodes,type_ignores=[]),"<mock queue>","exec"),ns)
    return ns,calls,data

def fixture(n=712):
    return [{"address":str(i),"mint":str(i),"rent":767350} for i in range(n)]

def test_712_accounts_45_batches_single_approval_exact_totals():
    ns,calls,data=harness()
    items=fixture()
    async def run():
        q=ns["_register_bulk_plan"](1,"wallet-id",items,5000)
        assert q["bulkBatches"]==45 and q["bulkAccounts"]==712
        assert q["bulkFeeLamports"]==225000
        assert q["bulkNetLamports"]==sum(i["rent"] for i in items)-225000
        # Queue never adds a newly available unrelated account.
        items.append({"address":"new","mint":"new","rent":9999})
        body={"bulkPlanId":q["bulkPlanId"],"batchIndex":0}
        for i in range(45):
            result=await ns["_rent_bulk_step"](1,{**body,"batchIndex":i},None)
            assert result["bulk"]["nextBatch"]==i+1
            assert result["bulk"]["status"]==("complete" if i==44 else "running")
        assert result["bulk"]["confirmedAccounts"]==712
        assert result["bulk"]["netLamports"]==q["bulkNetLamports"]
        assert len(calls)==45 and len({c[0] for c in calls})==45
        assert [a for _,batch in calls for a in batch]==[str(i) for i in range(712)]
        # A duplicate last request cannot sign a new batch.
        await ns["_rent_bulk_step"](1,{**body,"batchIndex":44},None)
        assert len(calls)==45
    asyncio.run(run())

def test_pending_reconciliation_never_resends_and_fee_ceiling():
    ns,calls,data=harness()
    async def run():
        q=ns["_register_bulk_plan"](1,"wallet-id",fixture(17),5000)
        body={"bulkPlanId":q["bulkPlanId"],"batchIndex":0}
        data["mode"]="pending"
        assert (await ns["_rent_bulk_step"](1,body,None))["bulk"]["status"]=="pending"
        assert (await ns["_rent_bulk_step"](1,body,None))["bulk"]["status"]=="pending"
        # Another batch cannot start until the same receipt is confirmed.
        assert (await ns["_rent_bulk_step"](1,{**body,"batchIndex":1},None))["bulk"]["status"]=="blocked"
        assert len(calls)==1
        data["last"]["status"]="confirmed"
        assert (await ns["_rent_bulk_step"](1,body,None))["bulk"]["nextBatch"]==1
        data["fee"]=6000
        result=await ns["_rent_bulk_step"](1,{**body,"batchIndex":1},None)
        assert result["bulk"]["status"]=="blocked" and len(calls)==1
        assert result["bulk"]["confirmedAccounts"]==16
    asyncio.run(run())

def test_wrong_owner_and_expired_plan_cannot_execute():
    ns,calls,data=harness()
    async def run():
        q=ns["_register_bulk_plan"](1,"wallet-id",fixture(17),5000)
        body={"bulkPlanId":q["bulkPlanId"],"batchIndex":0}
        try: await ns["_rent_bulk_step"](2,body,None)
        except ReclaimRejected: pass
        else: raise AssertionError("another user could execute the plan")
        ns["_BULK_PLANS"][q["bulkPlanId"]]["expires"]=time.monotonic()-1
        try: await ns["_rent_bulk_step"](1,body,None)
        except ReclaimRejected: pass
        else: raise AssertionError("expired plan accepted")
        assert not calls
    asyncio.run(run())
