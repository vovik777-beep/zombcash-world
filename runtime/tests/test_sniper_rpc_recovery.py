"""Regression: transient RPC failures do not strand unrelated Live operations."""
import asyncio
import os
import unittest
from unittest.mock import AsyncMock, patch

import sniper_execution as execution


class RpcRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {
            "HELIUS_RPC_URL": "https://helius.example",
            "PUBLICNODE_SOLANA_RPC_URL": "https://publicnode.example",
        }, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        for name, value in (
            ("_PROVIDER_COOLDOWN_UNTIL", {}),
            ("_PROVIDER_TRANSPORT_COOLDOWN_UNTIL", {}),
            ("_QUICKNODE_COOLDOWN_UNTIL", 0),
        ):
            patcher = patch.object(execution, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def names(self, **kwargs):
        return [name for _, _, name in execution._rpc_providers(**kwargs)]

    def test_execution_read_uses_helius_only_when_requested(self):
        self.assertNotIn("helius", self.names())
        self.assertIn("helius", self.names(execution_read=True))
        self.assertIn("helius", self.names(broadcast=True))
        self.assertNotIn("solana_public", self.names(broadcast=True))

    def test_read_and_simulation_timeouts_do_not_disable_relay(self):
        execution._cooldown_provider("helius", scope="read")
        execution._cooldown_provider("publicnode", scope="simulation")
        self.assertNotIn("helius", self.names(execution_read=True))
        self.assertNotIn("publicnode", self.names(broadcast=True, transport_scope="simulation"))
        self.assertIn("helius", self.names(broadcast=True))
        self.assertIn("publicnode", self.names(broadcast=True))
        self.assertTrue(execution.live_execution_ready())

    def test_actual_provider_limit_remains_global(self):
        execution._cooldown_provider("helius", 429, {})
        self.assertNotIn("helius", self.names(execution_read=True))
        self.assertNotIn("helius", self.names(broadcast=True))

    async def test_order_lookup_falls_back_to_helius(self):
        response = {"value": [{"confirmationStatus": "confirmed", "err": None}]}
        async def rpc(session, url, headers, payload, *, deadline):
            if url == "https://helius.example":
                return 200, {"result": response}, None
            return 200, {"result": {"value": [None]}}, None
        with patch.object(execution, "_rpc_response_once", side_effect=rpc):
            result = await execution.fetch_signature_status("1" * 88)
        self.assertEqual(result["confirmationStatus"], "confirmed")

    async def test_missing_transaction_quorum_remains_inconclusive(self):
        with patch.object(execution, "_solana_rpc_call", new=AsyncMock(
            side_effect=execution.LiveExecutionError("solana_rpc_absence_quorum_not_met")
        )):
            with self.assertRaisesRegex(execution.LiveExecutionError, "transaction_absence_unverified"):
                await execution.fetch_confirmed_transaction("1" * 88, attempts=1, require_definitive_absence=True)

    async def test_verified_absence_remains_recoverable(self):
        with patch.object(execution, "_solana_rpc_call", new=AsyncMock(return_value=None)):
            self.assertIsNone(await execution.fetch_confirmed_transaction(
                "1" * 88, attempts=1, require_definitive_absence=True))

    async def test_method_restriction_does_not_disable_broadcast_or_other_reads(self):
        calls = []
        async def rpc(session, url, headers, payload, *, deadline):
            calls.append((url, payload["method"]))
            if url == "https://publicnode.example" and payload["method"] == "getTokenAccountsByOwner":
                return 403, {"error": {"code": -32602, "message": "method restricted"}}, None
            return 200, {"result": {"value": []}}, None
        with patch.object(execution, "_rpc_response_once", side_effect=rpc):
            await execution._solana_rpc_call("getTokenAccountsByOwner", [])
            await execution._solana_rpc_call("getTokenAccountsByOwner", [])
            await execution._solana_rpc_call("getBalance", [])
        self.assertEqual(calls.count(("https://publicnode.example", "getTokenAccountsByOwner")), 1)
        self.assertIn(("https://publicnode.example", "getBalance"), calls)
        self.assertIn("publicnode", self.names(broadcast=True))
        self.assertNotIn("publicnode", execution._PROVIDER_COOLDOWN_UNTIL)

    async def test_account_forbidden_still_blocks_provider(self):
        async def rpc(session, url, headers, payload, *, deadline):
            if url == "https://publicnode.example":
                return 403, {"error": {"code": -32602, "message": "Invalid API key"}}, None
            return 200, {"result": {"value": []}}, None
        with patch.object(execution, "_rpc_response_once", side_effect=rpc):
            await execution._solana_rpc_call("getTokenAccountsByOwner", [])
        self.assertNotIn("publicnode", self.names(broadcast=True))

    async def test_malformed_status_is_not_absence_evidence(self):
        async def rpc(session, url, headers, payload, *, deadline):
            if url == "https://publicnode.example":
                return 200, {"result": {"value": [None]}}, None
            return 200, {"result": None}, None
        with patch.object(execution, "_rpc_response_once", side_effect=rpc):
            with self.assertRaisesRegex(execution.LiveExecutionError, "absence_quorum_not_met"):
                await execution.fetch_signature_status("1" * 88)


if __name__ == "__main__":
    unittest.main()
