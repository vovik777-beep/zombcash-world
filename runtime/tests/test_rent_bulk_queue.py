"""Pure mocked queue tests: no secrets, transaction signing, DB, or network."""
import ast
import os
import json
import tempfile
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
    directory=tempfile.TemporaryDirectory()
    ns={"_tempdir":directory,"PLAN_DIR":Path(directory.name),"Path":Path,"tempfile":tempfile,"os":os,"json":json,"EXPIRED_ERROR":"expired_signature_absent_accounts_unchanged","time":time,"uuid":uuid,"asyncio":asyncio,"ReclaimRejected":ReclaimRejected,"MAX_BATCH":16,
        "BULK_PLAN_TTL":2700,"_BULK_PLANS":{},"WALLET":owner,"_control":control,"_is_active":lambda _:False,
        "_accounts":accounts,"_verified_account":lambda item,account,burn:None,
        "_quote_batch":quote,"_execute_close_bundle":execute,"rent_status":status}
    wanted={"_plan_path","_get_plan","_save_plan","_prune_plans","_register_bulk_plan","_bulk_state","_bulk_request_deferrable","_advance_bulk","_rent_bulk_step"}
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
        ns["_BULK_PLANS"][q["bulkPlanId"]]["expires"]=time.time()-1
        try: await ns["_rent_bulk_step"](1,body,None)
        except ReclaimRejected: pass
        else: raise AssertionError("expired plan accepted")
        assert not calls
    asyncio.run(run())


def test_api_restart_during_signed_request_and_lost_response():
    ns,calls,data=harness()
    async def run():
        q=ns["_register_bulk_plan"](1,"wallet-id",fixture(17),5000)
        body={"bulkPlanId":q["bulkPlanId"],"batchIndex":0}
        data["mode"]="pending"
        assert (await ns["_rent_bulk_step"](1,body,None))["bulk"]["status"]=="pending"
        ns["_BULK_PLANS"].clear()  # Simulate a real worker restart.
        assert (await ns["_rent_bulk_step"](1,body,None))["bulk"]["status"]=="pending"
        assert len(calls)==1
        data["last"]["status"]="confirmed"
        assert (await ns["_rent_bulk_step"](1,body,None))["bulk"]["nextBatch"]==1
        ns["_BULK_PLANS"].clear()
        # The HTTP confirmation response was lost, so the UI still has cursor zero.
        assert (await ns["_rent_bulk_step"](1,body,None))["bulk"]["nextBatch"]==1
        assert len(calls)==1
        data["mode"]="confirmed"
        assert (await ns["_rent_bulk_step"](1,{**body,"batchIndex":1},None))["bulk"]["status"]=="complete"
        assert len(calls)==2
    asyncio.run(run())


def test_server_disconnect_after_broadcast_recovers_durable_cursor_without_resend():
    ns,calls,data=harness()
    async def run():
        q=ns["_register_bulk_plan"](1,"wallet-id",fixture(17),5000)
        body={"bulkPlanId":q["bulkPlanId"],"batchIndex":0}
        data["mode"]="pending"
        original=ns["_execute_close_bundle"]
        async def disconnect_after_send(user,req,request_id,preview,bundle):
            await original(user,req,request_id,preview,bundle)
            raise ConnectionError("simulated server disconnect after send")
        ns["_execute_close_bundle"]=disconnect_after_send
        try:
            await ns["_rent_bulk_step"](1,body,None)
        except ConnectionError:
            pass
        else:
            raise AssertionError("simulated disconnect did not interrupt the request")
        assert len(calls)==1
        # The server process disappears; only the fsynced plan and DB receipt remain.
        ns["_BULK_PLANS"].clear()
        ns["rent_status"]=lambda user,req: asyncio.sleep(0,result={"request":{**data["last"],"status":"confirmed"}})
        recovered=await ns["_rent_bulk_step"](1,body,None)
        assert recovered["bulk"]["nextBatch"]==1
        assert recovered["bulk"]["successfulBatches"]==1
        assert len(calls)==1  # Recovery reconciles; it never broadcasts again.
    asyncio.run(run())


def test_proven_expiry_defers_batch_and_continues_next_batch():
    ns,calls,data=harness()
    async def run():
        q=ns["_register_bulk_plan"](1,"wallet-id",fixture(17),5000)
        body={"bulkPlanId":q["bulkPlanId"],"batchIndex":0}
        data["mode"]="pending"
        assert (await ns["_rent_bulk_step"](1,body,None))["bulk"]["status"]=="pending"
        data["last"].update(status="skipped",error=ns["EXPIRED_ERROR"])
        deferred=await ns["_rent_bulk_step"](1,body,None)
        assert deferred["bulk"]["status"]=="running"
        assert deferred["bulk"]["nextBatch"]==1
        assert deferred["bulk"]["deferredBatches"]==1
        assert deferred["bulk"]["deferredAccounts"]==16
        assert deferred["bulk"]["successfulBatches"]==0
        assert deferred["bulk"]["waitingBatches"]==0
        assert deferred["bulk"]["failedBatches"]==1
        assert deferred["bulk"]["remainingBatches"]==1
        assert len(calls)==1  # The expired signed transaction was never replayed.
        data["mode"]="confirmed"
        next_result=await ns["_rent_bulk_step"](1,{"bulkPlanId":q["bulkPlanId"],"batchIndex":1},None)
        assert next_result["bulk"]["status"]=="complete"
        assert next_result["bulk"]["nextBatch"]==2
        assert next_result["bulk"]["deferredBatches"]==1
        assert next_result["bulk"]["successfulBatches"]==1
        assert next_result["bulk"]["successfulAccounts"]==1
        assert next_result["bulk"]["failedBatches"]==1
        assert next_result["bulk"]["waitingBatches"]==0
        assert next_result["bulk"]["remainingBatches"]==0
        assert len(calls)==2
        assert set(calls[0][1]).isdisjoint(set(calls[1][1]))
    asyncio.run(run())

def test_confirmed_failure_is_deferred_and_next_batch_continues_without_replay():
    ns,calls,data=harness()
    async def run():
        q=ns["_register_bulk_plan"](1,"wallet-id",fixture(17),5000)
        body={"bulkPlanId":q["bulkPlanId"],"batchIndex":0}
        data["mode"]="pending"
        await ns["_rent_bulk_step"](1,body,None)
        data["last"].update(status="failed",error="confirmed_chain_failure")
        deferred=await ns["_rent_bulk_step"](1,body,None)
        assert deferred["bulk"]["status"]=="running"
        assert deferred["bulk"]["failedBatches"]==1
        assert deferred["bulk"]["deferredAccounts"]==16
        assert len(calls)==1  # Never replay the finalized failed signature.
        data["mode"]="confirmed"
        done=await ns["_rent_bulk_step"](1,{"bulkPlanId":q["bulkPlanId"],"batchIndex":1},None)
        assert done["bulk"]["status"]=="complete"
        assert done["bulk"]["successfulBatches"]==1
        assert done["bulk"]["failedBatches"]==1
        assert len(calls)==2
    asyncio.run(run())


def test_disk_error_never_starts_new_claim():
    ns,calls,data=harness()
    async def run():
        q=ns["_register_bulk_plan"](1,"wallet-id",fixture(17),5000)
        def fail(plan): raise OSError("disk unavailable")
        ns["_save_plan"]=fail
        try:
            await ns["_rent_bulk_step"](1,{"bulkPlanId":q["bulkPlanId"],"batchIndex":0},None)
        except OSError: pass
        else: raise AssertionError("persistence failure must fail closed")
        assert not calls
    asyncio.run(run())


def test_expiry_requires_well_formed_absence_finalized_height_and_unchanged_accounts():
    from datetime import datetime,timedelta,timezone
    src=ast.parse(SRC.read_text())
    async def scenario(values, height, history, changed, age=1300):
        actions=[]
        async def rpc(method,params):
            actions.append(method)
            if method=="getSignatureStatuses":return values
            if method=="getBlockHeight":
                assert params==[{"commitment":"finalized"}]
                return height
            if method=="getTransaction":return history
            raise AssertionError(method)
        async def accounts(items):return [None if changed else {"same":True} for _ in items]
        def verify(item,account,burn):
            if not account:raise ReclaimRejected("changed")
        async def control(req,owner,action,**kwargs):
            actions.append(action)
            assert action=="abandon_expired" and kwargs["block_height"]>100
            return {"ok":True}
        namespace={"datetime":datetime,"timezone":timezone,"SIGNED_EXPIRY_SECONDS":1200,"EXPIRED_ERROR":"expired_signature_absent_accounts_unchanged","_rent_rpc":rpc,"_accounts":accounts,"_verified_account":verify,"_control":control}
        wanted={"_public_status","_reconcile"}
        nodes=[n for n in src.body if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)) and n.name in wanted]
        exec(compile(ast.Module(body=nodes,type_ignores=[]),"<reconcile mock>","exec"),namespace)
        row={"status":"signed","signature":"test","request_id":"id","last_valid_block_height":100,"updated_at":(datetime.now(timezone.utc)-timedelta(seconds=age)).isoformat(),"items":[{"rent":1000}]}
        result=await namespace["_reconcile"](1,None,row)
        return result,actions
    async def run():
        for bad in (None,{},{"value":[]},{"value":[None,None]}):
            result,actions=await scenario(bad,200,None,False)
            assert result["status"]=="signed" and actions==["getSignatureStatuses"]
        for height,history,changed,age in ((99,None,False,1300),(200,{"found":True},False,1300),(200,None,True,1300)):
            result,actions=await scenario({"value":[None]},height,history,changed,age)
            assert result["status"]=="signed" and "abandon_expired" not in actions
        result,actions=await scenario({"value":[None]},200,None,False)
        assert result["status"]=="skipped" and actions[-1]=="abandon_expired"
    asyncio.run(run())



def test_database_expiry_guard_is_block_height_only():
    migration = SRC.parents[1] / "supabase" / "migrations" / "20261224182826_rent_reclaim_blockheight_expiry.sql"
    sql = migration.read_text()
    assert "interval '20 minutes'" not in sql
    assert "p_action='abandon_expired' AND r.status='signed' AND r.signature=p_signature" in sql
    assert "r.last_valid_block_height IS NOT NULL AND p_block_height>r.last_valid_block_height" in sql


def test_send_wait_is_bounded_and_durable_before_broadcast():
    tree = ast.parse(SRC.read_text())
    node = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "_execute_close_bundle")
    text = ast.unparse(node)
    assert '_rent_send_signed_transaction(encoded, signature)' in text
    assert 'timeout_seconds=8' not in text
    assert 'asyncio.wait_for(_reconcile(telegram_id, req, row), timeout=6)' in text
    assert text.index("'sign'") < text.index("_rent_send_signed_transaction")
    assert 'rent_confirmation_pending_do_not_resend' in text
