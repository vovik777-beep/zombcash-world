import ast
import asyncio
import importlib.util
import sys
import time
import unittest
import uuid
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock, patch

ROOT=Path(__file__).resolve().parents[1]
MINT="EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
WID=str(uuid.uuid4())

def module():
    stub=ModuleType("sniper_execution")
    stub.SOL_MINT="So11111111111111111111111111111111111111112"
    stub.live_execution_ready=lambda:True
    for name in ("get_wallet_token_balance","simulate_jupiter_sell","execute_jupiter_local_trade","fetch_signature_status","fetch_confirmed_transaction","fetch_wallet_signatures_since_with_status","_solana_rpc_call"):
        setattr(stub,name,AsyncMock())
    spec=importlib.util.spec_from_file_location("quote_conversion_test_module",ROOT/"sniper_quote_conversion.py")
    m=importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules,{"sniper_execution":stub}):
        spec.loader.exec_module(m)
    m.get_wallet_token_balance.return_value={"amount":"1.25","decimals":6}
    m.simulate_jupiter_sell.return_value={"ok":True,"outAmount":"222000","minAmountOut":"220000","manualCostLamports":6000}
    return m

class ConversionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.m=module()
        self.calls=[]
        self.info={"walletId":WID,"available":"2.5","blocked":False,"latest":None}
        self.claim=True
    async def rpc(self,method,path,*,payload):
        self.calls.append(path)
        if path.endswith("wallet_get"):
            return {"walletId":WID,"status":"active","custodyMode":"managed","publicKey":"wallet"}
        if path.endswith("conversion_info"):
            return self.info
        if path.endswith("wallet_secret"): return "mock-not-a-real-key"
        if path.endswith("conversion_claim"): return self.claim
        raise AssertionError(path)
    async def test_preview_never_signs_or_claims(self):
        q=await self.m.handle_quote_conversion(1,{"mint":MINT,"action":"preview"},self.rpc)
        self.assertEqual(q["amount"],"1.25")
        self.assertEqual(q["minOutLamports"],"220000")
        self.assertNotIn("rpc/sniper_wallet_secret",self.calls)
        self.m.execute_jupiter_local_trade.assert_not_awaited()
    async def test_claim_rejection_never_submits(self):
        self.claim=False
        sent=[]
        async def executor(**kwargs):
            await kwargs["before_broadcast"]("x"*88,123)
            sent.append(True)
        self.m.execute_jupiter_local_trade.side_effect=executor
        with self.assertRaisesRegex(ValueError,"already_reserved"):
            await self.m.handle_quote_conversion(1,{"mint":MINT,"action":"convert","amount":"1.25","minOutLamports":"220000","requestId":str(uuid.uuid4()),"confirmation":"CONVERT RECEIPT TO SOL"},self.rpc)
        self.assertEqual(sent,[])
    async def test_changed_amount_blocks_before_secret(self):
        with self.assertRaisesRegex(ValueError,"balance_changed"):
            await self.m.handle_quote_conversion(1,{"mint":MINT,"action":"convert","amount":"2.5","minOutLamports":"220000","requestId":str(uuid.uuid4()),"confirmation":"CONVERT RECEIPT TO SOL"},self.rpc)
        self.assertNotIn("rpc/sniper_wallet_secret",self.calls)
    async def test_active_position_blocks(self):
        self.info["blocked"]=True
        with self.assertRaisesRegex(ValueError,"active_trading"):
            await self.m.handle_quote_conversion(1,{"mint":MINT,"action":"preview"},self.rpc)
    async def test_ambiguous_broadcast_keeps_reservation(self):
        async def executor(**kwargs):
            await kwargs["before_broadcast"]("x"*88,123)
            raise TimeoutError("transport lost")
        self.m.execute_jupiter_local_trade.side_effect=executor
        result=await self.m.handle_quote_conversion(1,{"mint":MINT,"action":"convert","amount":"1.25","minOutLamports":"220000","requestId":str(uuid.uuid4()),"confirmation":"CONVERT RECEIPT TO SOL"},self.rpc)
        self.assertEqual(result["status"],"pending")
        self.assertEqual(result["signature"],"x"*88)
    async def test_pending_cannot_be_resubmitted(self):
        self.info["latest"]={"status":"pending","requestId":str(uuid.uuid4()),"signature":"x"*88,"amount":"1.25"}
        self.m.fetch_confirmed_transaction.return_value=None
        self.m.fetch_signature_status.return_value=None
        result=await self.m.handle_quote_conversion(1,{"mint":MINT,"action":"convert"},self.rpc)
        self.assertEqual(result["status"],"pending")
        self.m.execute_jupiter_local_trade.assert_not_awaited()

class MayhemCacheTests(unittest.TestCase):
    def test_cache_scoped_and_clear_on_settings(self):
        tree=ast.parse((ROOT/"sniper_live_engine.py").read_text())
        funcs=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in ("_mayhem_refused","_remember_mayhem_refusal","clear_mayhem_refusals")]
        ns={"time":time,"_MAYHEM_REFUSALS":{},"_MAYHEM_REFUSAL_TTL":300,"_MAYHEM_REFUSAL_LIMIT":2}
        exec(compile(ast.Module(body=funcs,type_ignores=[]),"<cache>","exec"),ns)
        ns["_remember_mayhem_refusal"](1,MINT)
        self.assertTrue(ns["_mayhem_refused"](1,MINT))
        self.assertFalse(ns["_mayhem_refused"](2,MINT))
        ns["clear_mayhem_refusals"](1)
        self.assertFalse(ns["_mayhem_refused"](1,MINT))

if __name__=="__main__": unittest.main()
