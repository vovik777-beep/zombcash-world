"""Offline regression tests for RPC failover; no real transaction is sent."""
import ast
import asyncio
import base64
import json
import logging
import os
import time
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, AsyncMock
from aiohttp import web, ClientConnectorSSLError, ClientConnectorCertificateError

ROOT = Path(__file__).resolve().parents[1]
NAMES = {"_rpc_providers", "_rpc_outage", "_cooldown_provider", "_cooldown_rpc_transport_exception", "_rpc_response_once",
         "_send_signed_rpc", "_simulate_signed_rpc", "probe_read_rpc_providers", "LiveExecutionError"}


class SyntheticTx:
    @staticmethod
    def from_bytes(raw):
        if raw != b"synthetic-signed-transaction":
            raise ValueError("unexpected bytes")
        return SimpleNamespace(signatures=["synthetic-signature"])


def load_functions():
    tree = ast.parse((ROOT / "sniper_execution.py").read_text())
    nodes = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.name in NAMES]
    ns = dict(os=os, time=time, asyncio=asyncio, base64=base64,
              log=logging.getLogger(__name__), VersionedTransaction=SyntheticTx,
              ClientConnectorSSLError=ClientConnectorSSLError, ClientConnectorCertificateError=ClientConnectorCertificateError,
              ClientSession=None, ClientTimeout=lambda **kwargs: kwargs,
              _QUICKNODE_COOLDOWN_UNTIL=0., _PROVIDER_COOLDOWN_UNTIL={}, _PROVIDER_TRANSPORT_COOLDOWN_UNTIL={},
              _EXECUTION_READ_EMERGENCY_LAST_ATTEMPT={}, _EXECUTION_READ_EMERGENCY_LOCK=threading.Lock(),
              _PUBLICNODE_RPC="https://solana-rpc.publicnode.com")
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(ROOT/"sniper_execution.py"), "exec"), ns)
    return ns


class RpcResilienceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.environment = patch.dict(os.environ, {"HELIUS_RPC_URL":"https://helius.invalid",
            "QUICKNODE_RPC_URL":"https://quicknode.invalid", "QUICKNODE_AUTH_TOKEN":"test",
            "PUBLICNODE_SOLANA_RPC_URL":"https://publicnode.invalid",
            "ALCHEMY_SOLANA_RPC_URL":"https://alchemy.invalid",
            "CHAINSTACK_SOLANA_RPC_URL":"https://chainstack.invalid",
            "SOLANATRACKER_SOLANA_RPC_URL":"https://solanatracker.invalid",
            "ONFINALITY_SOLANA_RPC_URL":"https://onfinality.invalid"}, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.ns = load_functions()
        self.payload = {"jsonrpc":"2.0","id":1,"method":"sendTransaction",
                        "params":[base64.b64encode(b"synthetic-signed-transaction").decode(),
                                  {"encoding":"base64","preflightCommitment":"confirmed"}]}
        self.signature = "synthetic-signature"

    def test_method_transport_timeout_does_not_disable_other_read_methods(self):
        ns = self.ns
        cooldowns = ns["_PROVIDER_TRANSPORT_COOLDOWN_UNTIL"]
        previous = dict(cooldowns)
        try:
            cooldowns.clear()
            ns["_cooldown_provider"]("chainstack", scope="method:getTokenSupply")
            now = time.monotonic()
            self.assertGreater(cooldowns[("chainstack", "method:getTokenSupply")], now)
            providers = ns["_rpc_providers"](reserve_first=True, execution_read=True)
            chainstack = next(item for item in providers if item[2] == "chainstack")
            self.assertEqual(chainstack[2], "chainstack")
            self.assertNotIn(("chainstack", "read"), cooldowns)
        finally:
            cooldowns.clear()
            cooldowns.update(previous)

    def test_emergency_read_fallback_respects_provider_wide_cooldowns(self):
        ns = self.ns
        now = time.monotonic()
        for name in ("publicnode", "quicknode", "chainstack", "alchemy", "solanatracker", "onfinality", "helius", "solana_public"):
            ns["_PROVIDER_COOLDOWN_UNTIL"][name] = now + 300
        # Provider-wide cooldowns (auth, quota, HTTP 429, exhausted credits)
        # must remain authoritative; emergency reads may bypass only a
        # method-specific transport cooldown on otherwise eligible providers.
        normal = ns["_rpc_providers"](reserve_first=True, execution_read=True)
        self.assertEqual(normal, [])
        self.assertNotIn("bypass_cooldown", ns["_rpc_providers"].__code__.co_varnames)
        self.assertNotIn("solana_public", [item[2] for item in ns["_rpc_providers"](broadcast=True)])

    def test_execution_read_provider_group_includes_token_supply_and_multi_account_reads(self):
        source = (ROOT / "sniper_execution.py").read_text()
        execution_read = source.split("execution_read = method in ", 1)[1].split("\n", 1)[0]
        self.assertIn('"getMultipleAccounts"', execution_read)
        self.assertIn('"getAccountInfo"', execution_read)
        self.assertIn('"getTokenAccountsByOwner"', execution_read)
        self.assertIn('"getTokenSupply"', execution_read)
        self.assertIn('_cooldown_rpc_transport_exception(provider_name, exc, scope="method:" + method)', source)

    async def test_exhausted_helius_and_quicknode_use_publicnode_with_same_bytes(self):
        ns = self.ns
        calls = []
        async def call(session,url,headers,payload,**kwargs):
            calls.append((url,payload))
            if url.endswith("publicnode.invalid"):
                return 200, {"result":self.signature}, None
            return 429, {"error":{"message":"credit limit exceeded"}}, None
        ns["_rpc_response_once"] = call
        status, body, name = await ns["_send_signed_rpc"](None,self.payload,self.signature)
        self.assertEqual((status,name), (200,"publicnode"))
        self.assertEqual(body["result"],self.signature)
        self.assertEqual(len(calls),4)
        self.assertTrue(all(p is self.payload for _,p in calls))
        self.assertEqual([p[2] for p in ns["_rpc_providers"](broadcast=True)],["publicnode"])
        self.assertGreater(ns["_PROVIDER_COOLDOWN_UNTIL"]["helius"]-time.monotonic(), 3500)

    async def test_timeout_then_preflight_rejection_remains_unknown(self):
        ns = self.ns
        ns["_rpc_response_once"] = AsyncMock(side_effect=[
            asyncio.TimeoutError(), (200,{"error":{"code":-32002,"message":"simulation failed"}},None)])
        status, body, _ = await ns["_send_signed_rpc"](None,self.payload,self.signature)
        self.assertEqual(status,503)
        self.assertIsNone(body)
        self.assertEqual(ns["_rpc_response_once"].await_count,2)

    async def test_definitive_rejection_not_retried_by_transport(self):
        ns = self.ns
        reject = {"error":{"code":-32002,"message":"simulation failed"}}
        ns["_rpc_response_once"] = AsyncMock(return_value=(200,reject,None))
        status, body, _ = await ns["_send_signed_rpc"](None,self.payload,self.signature)
        self.assertEqual((status,body),(200,reject))
        self.assertEqual(ns["_rpc_response_once"].await_count,1)

    async def test_wrong_signature_blocked_before_network(self):
        self.ns["_rpc_response_once"] = AsyncMock()
        with self.assertRaisesRegex(RuntimeError,"signature_mismatch"):
            await self.ns["_send_signed_rpc"](None,self.payload,"wrong")
        self.ns["_rpc_response_once"].assert_not_awaited()

    async def test_simulation_fallback_preserves_payload(self):
        ns = self.ns
        simulate = {"method":"simulateTransaction","params":["synthetic",{"sigVerify":True}]}
        replies = [(429, {"error":{"message":"quota"}}, None),
                   (429, {"error":{"message":"daily request limit"}}, None),
                   (200, {"result":{"value":{"err":None}}}, None)]
        ns["_rpc_response_once"] = AsyncMock(side_effect=replies)
        result = await ns["_simulate_signed_rpc"](None,simulate,"https://helius.invalid")
        self.assertIsNone(result["result"]["value"]["err"])
        self.assertTrue(all(c.args[3] is simulate for c in ns["_rpc_response_once"].await_args_list))

    def test_public_foundation_is_read_only(self):
        send = self.ns["_rpc_providers"](broadcast=True)
        read = self.ns["_rpc_providers"]()
        self.assertEqual([x[2] for x in send],["helius","quicknode","alchemy","publicnode"])
        self.assertEqual([x[2] for x in read],["chainstack","alchemy","solanatracker","onfinality","quicknode","publicnode","solana_public"])
        reserve_read = self.ns["_rpc_providers"](reserve_first=True)
        self.assertEqual([x[2] for x in reserve_read[:2]], ["publicnode", "quicknode"])
        self.assertNotIn("chainstack", [x[2] for x in send])
        self.assertNotIn("solanatracker", [x[2] for x in send])
        self.assertNotIn("onfinality", [x[2] for x in send])

    def test_paid_read_providers_are_never_broadcast(self):
        send = self.ns["_rpc_providers"](broadcast=True)
        read = self.ns["_rpc_providers"]()
        read_names = [item[2] for item in read]
        send_names = [item[2] for item in send]
        self.assertEqual(read_names[:4], ["chainstack", "alchemy", "solanatracker", "onfinality"])
        self.assertIn("alchemy", send_names)
        for provider in ("chainstack", "solanatracker", "onfinality"):
            self.assertNotIn(provider, send_names)


    def test_alchemy_is_optional_in_broadcast_chain(self):
        with patch.dict(os.environ, {"ALCHEMY_SOLANA_RPC_URL": ""}):
            names = [item[2] for item in self.ns["_rpc_providers"](broadcast=True)]
        self.assertEqual(names, ["helius", "quicknode", "publicnode"])

    async def test_timeout_then_quicknode_rejection_logs_both_and_keeps_unknown(self):
        ns = self.ns
        ns["_rpc_response_once"] = AsyncMock(side_effect=[
            asyncio.TimeoutError(),
            (200, {"error": {"code": -32002, "message": "simulation failed"}}, None),
        ])
        with self.assertLogs(ns["log"], level="WARNING") as captured:
            status, body, _ = await ns["_send_signed_rpc"](None, self.payload, self.signature)
        self.assertEqual(status, 503)
        self.assertIsNone(body)
        logs = "\\n".join(captured.output)
        self.assertIn("provider=helius", logs)
        self.assertIn("outcome=ambiguous", logs)
        self.assertIn("provider=quicknode", logs)
        self.assertIn("outcome=rejected", logs)
        self.assertNotIn("https://", logs)
        self.assertNotIn(self.signature, logs)
        self.assertNotIn("synthetic-signed-transaction", logs)

    async def test_timeout_then_alchemy_acceptance_uses_same_signed_payload(self):
        ns = self.ns
        calls = []
        async def call(session, url, headers, payload, **kwargs):
            calls.append((url, payload))
            if url.endswith("alchemy.invalid"):
                return 200, {"result": self.signature}, None
            raise asyncio.TimeoutError()
        ns["_rpc_response_once"] = call
        status, body, name = await ns["_send_signed_rpc"](None, self.payload, self.signature)
        self.assertEqual((status, name), (200, "alchemy"))
        self.assertEqual(body["result"], self.signature)
        self.assertEqual([url.rsplit("/", 1)[-1] for url, _ in calls],
                         ["helius.invalid", "quicknode.invalid", "alchemy.invalid"])
        self.assertTrue(all(payload is self.payload for _, payload in calls))

    async def test_read_rpc_health_probe_checks_each_provider_without_broadcast(self):
        ns = self.ns
        calls = []
        class FakeSession:
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                return False
        ns["ClientSession"] = lambda **kwargs: FakeSession()
        async def fake_call(session, url, headers, payload, **kwargs):
            calls.append((url, payload["method"]))
            return 200, {"result": {"solana-core": "test-version"}}, None
        ns["_rpc_response_once"] = fake_call
        outcomes = await ns["probe_read_rpc_providers"]()
        self.assertEqual(set(outcomes), {"chainstack", "alchemy", "solanatracker", "onfinality", "quicknode", "publicnode", "solana_public"})
        self.assertTrue(all(value == "healthy" for value in outcomes.values()))
        self.assertEqual(len(calls), 7)
        self.assertTrue(all(method == "getVersion" for _, method in calls))
        self.assertFalse(any("helius.invalid" in url for url, _ in calls))

    async def test_disabled_paper_route_does_not_dispatch_handler(self):
        tree = ast.parse((ROOT/"api_server.py").read_text())
        node = next(x for x in tree.body if isinstance(x,ast.AsyncFunctionDef) and x.name=="cors_middleware")
        node.decorator_list = []
        ns = dict(web=web,os=os,ALLOWED_ORIGIN="https://example.invalid")
        exec(compile(ast.Module(body=[node],type_ignores=[]),str(ROOT/"api_server.py"),"exec"),ns)
        handler=AsyncMock()
        request=SimpleNamespace(method="GET",path="/api/sniper/boost-paper",headers={})
        response=await ns["cors_middleware"](request,handler)
        self.assertEqual(response.status,503)
        self.assertEqual(json.loads(response.text)["error"],"paper_runtime_disabled")
        handler.assert_not_awaited()

    def test_confirmed_transaction_reader_supports_v1(self):
        source = (ROOT / "sniper_execution.py").read_text()
        self.assertIn('"maxSupportedTransactionVersion": 1', source)

    def test_live_only_workers_and_credit_saving_defaults(self):
        source=(ROOT/"sniper_launch_feed.py").read_text()
        self.assertIn('paper_runtime_enabled = _source_enabled("SNIPER_PAPER_RUNTIME_ENABLED", False)',source)
        self.assertIn('not _source_enabled("SNIPER_HELIUS_CREDIT_SAVING", True)',source)
        self.assertIn('live_entry_worker(supabase_request, FEED_STATE, launch_enabled)',source)
        self.assertIn('live_exit_worker(supabase_request, FEED_STATE)',source)


if __name__ == "__main__":
    unittest.main()
