"""Safety regressions: no on-chain writes or real keys in tests."""
import asyncio
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch
from solders.pubkey import Pubkey
import sniper_wallet_rent as rent
from sniper_wallet_withdrawal import TOKEN_PROGRAM, ASSOCIATED_TOKEN_PROGRAM


def row(amount="0", *, state="initialized", mint=None):
    mint = mint or str(Pubkey.new_unique())
    addr, _ = Pubkey.find_program_address(
        [bytes(Pubkey.from_string(rent.WALLET)), bytes(Pubkey.from_string(TOKEN_PROGRAM)), bytes(Pubkey.from_string(mint))],
        Pubkey.from_string(ASSOCIATED_TOKEN_PROGRAM))
    return {"pubkey":str(addr), "account":{"owner":TOKEN_PROGRAM, "lamports":2039280, "executable":False,
        "data":{"parsed":{"type":"account","info":{"owner":rent.WALLET,"mint":mint,"state":state,
          "isNative":False,"tokenAmount":{"amount":amount,"decimals":6}}}}}}, mint


class WalletRentSafetyTests(unittest.TestCase):
    def test_public_preview_omits_per_account_inventory(self):
        response = {"ok": True, "inventory": {
            "counts": {"total": 1, "safeToClose": 1},
            "accounts": [{"address": "token-account-secret", "mint": "mint-secret"}],
            "safeAccounts": [{"address": "token-account-secret"}],
            "hasUnknown": False}}
        with patch.object(rent, "_build_close_preview",
                          new=AsyncMock(return_value=(response, None))):
            public = asyncio.run(rent.rent_preview(123, AsyncMock()))
        self.assertIn("counts", public["inventory"])
        self.assertNotIn("accounts", public["inventory"])
        self.assertNotIn("safeAccounts", public["inventory"])
    def test_inventory_separates_untracked_and_tracked_token_balances(self):
        empty, mint_empty = row()
        funded, mint_funded = row("250")
        unknown_mint = str(Pubkey.new_unique())
        untracked, _ = row("7", mint=unknown_mint)
        safe_item = {"address": empty["pubkey"], "mint": mint_empty}
        inventory = rent._account_inventory(
            [{"value":[empty, funded, untracked]}],
            {mint_empty}, {mint_empty, mint_funded},
            safe_items=[safe_item],
            position_statuses={mint_empty:["closed"], mint_funded:["parked"]})
        self.assertEqual(inventory["counts"]["total"], 3)
        self.assertEqual(inventory["counts"]["eligibleEmpty"], 1)
        self.assertEqual(inventory["counts"]["safeToClose"], 1)
        self.assertEqual(inventory["counts"]["trackedNonempty"], 1)
        self.assertEqual(inventory["counts"]["parkedNonSolAssets"], 1)
        self.assertEqual(inventory["counts"]["untracked"], 1)
        self.assertFalse(inventory["hasUnknown"])
        self.assertTrue(inventory["accounts"][0]["safeToClose"])
        self.assertEqual(inventory["accounts"][0]["bucket"], "SAFE TO CLOSE")
        self.assertEqual(inventory["accounts"][1]["bucket"], "PARKED NON-SOL ASSETS")
        self.assertEqual(inventory["accounts"][1]["positionStatuses"], ["parked"])
        self.assertEqual(inventory["accounts"][2]["status"], "untracked_mint")
        self.assertEqual(inventory["accounts"][2]["bucket"], "UNTRACKED NON-SOL ASSETS")
        self.assertFalse(inventory["accounts"][2]["safeToClose"])
        self.assertEqual(len(inventory["safeAccounts"]), 1)

    def test_untracked_empty_mint_can_be_reclaimed_without_trade_position(self):
        empty, mint = row()
        candidates = rent._untracked_mints_from_snapshot([{"value":[empty]}], set())
        items = rent._safe_items([{"value":[empty]}], candidates)
        inventory = rent._account_inventory(
            [{"value":[empty]}], candidates, set(), safe_items=items)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["mint"], mint)
        self.assertTrue(inventory["accounts"][0]["safeToClose"])
        self.assertEqual(inventory["accounts"][0]["bucket"], "SAFE TO CLOSE")
        self.assertEqual(inventory["counts"]["untracked"], 0)

    def test_untracked_nonempty_mint_is_never_reclaimable(self):
        funded, mint = row("1")
        candidates = rent._untracked_mints_from_snapshot([{"value":[funded]}], set())
        items = rent._safe_items([{"value":[funded]}], candidates)
        inventory = rent._account_inventory(
            [{"value":[funded]}], candidates, set(), safe_items=items)
        self.assertEqual(items, [])
        self.assertFalse(inventory["accounts"][0]["safeToClose"])
        self.assertEqual(inventory["accounts"][0]["bucket"], "UNTRACKED NON-SOL ASSETS")

    def test_inventory_marks_malformed_account_unknown(self):
        inventory = rent._account_inventory([{"value":[{}]}], set(), set())
        self.assertTrue(inventory["hasUnknown"])
        self.assertEqual(inventory["counts"]["unknown"], 1)
        self.assertEqual(inventory["accounts"][0]["status"], "unknown")

    def test_only_verified_empty_accounts_from_eligible_closed_mints(self):
        good, mint = row()
        nonempty, mint2 = row("1")
        frozen, mint3 = row(state="frozen")
        not_closed, mint4 = row()
        bad, mint5 = row()
        bad["pubkey"] = str(Pubkey.new_unique())
        items = rent._safe_items([{"value":[good,nonempty,frozen,not_closed,bad]}], {mint,mint2,mint3,mint5})
        self.assertEqual(len(items),1)
        self.assertEqual(items[0]["address"],good["pubkey"])
        self.assertEqual(items[0]["amount"],"0")
        self.assertNotIn(mint4, {item["mint"] for item in items})

    def test_nonempty_sibling_blocks_empty_account_for_same_mint(self):
        empty, mint = row()
        funded, _ = row("1", mint=mint)
        items = rent._safe_items([{"value":[empty,funded]}], {mint})
        self.assertEqual(items, [])

    def test_noncanonical_sibling_blocks_empty_account_for_same_mint(self):
        empty, mint = row()
        other, _ = row(mint=mint)
        other["pubkey"] = str(Pubkey.new_unique())
        items = rent._safe_items([{"value":[empty,other]}], {mint})
        self.assertEqual(items, [])

    def test_malformed_account_snapshot_fails_closed(self):
        good, mint = row()
        with self.assertRaisesRegex(rent.ReclaimRejected, "token_account_snapshot_incomplete"):
            rent._safe_items([{"value":[good,{}]}], {mint})

    def test_hash_binds_amount_and_fee(self):
        account,mint=row()
        items=rent._safe_items([{"value":[account]}],{mint})
        self.assertNotEqual(rent._preview_hash(items,5000),rent._preview_hash(items,6000))
        changed=[dict(items[0],rent=items[0]["rent"]+1)]
        self.assertNotEqual(rent._preview_hash(items,5000),rent._preview_hash(changed,5000))

    def test_all_rent_rpc_calls_use_diagnostic_transport(self):
        import ast
        from pathlib import Path
        source = Path(rent.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        legacy_calls = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_rpc"
        ]
        self.assertEqual(legacy_calls, [])
        self.assertIn('await _rent_rpc("getFeeForMessage"', source)
        self.assertIn('await _rent_rpc("getBalance"', source)
        self.assertIn('await _rent_rpc("getSignatureStatuses"', source)
        self.assertIn('await _rent_rpc("getBlockHeight"', source)
        self.assertIn('await _rent_rpc("getTransaction"', source)
        self.assertIn('await _rent_rpc("simulateTransaction"', source)

    def test_rent_read_rpc_uses_shared_provider_failover(self):
        expected = {"value": [{"pubkey": "canonical-account"}]}
        with patch("sniper_execution._solana_rpc_call", new=AsyncMock(return_value=expected)) as rpc:
            actual = asyncio.run(rent._rent_rpc(
                "getTokenAccountsByOwner",
                [rent.WALLET, {"programId": TOKEN_PROGRAM}, {"encoding": "jsonParsed"}],
            ))
        self.assertEqual(actual, expected)
        rpc.assert_awaited_once()

    def test_rent_read_rpc_fails_closed_after_all_providers_fail(self):
        with patch("sniper_execution._solana_rpc_call",
                   new=AsyncMock(side_effect=RuntimeError("all providers invalid JSON"))):
            with self.assertRaisesRegex(rent.ReclaimRejected,
                                        "rent_rpc_gettokenaccountsbyowner_unavailable"):
                asyncio.run(rent._rent_rpc("getTokenAccountsByOwner", []))

    def test_rpc_error_detail_preserves_provider_code_and_message(self):
        detail = rent._rpc_error_detail(
            {"error":{"code":-32002,"message":"Transaction simulation failed"}},
            200)
        self.assertIn("-32002", detail)
        self.assertIn("Transaction simulation failed", detail)
        self.assertEqual(rent._rpc_error_detail({}, 429), "http_status=429")
        self.assertEqual(rent._rpc_error_detail({"result":None}, 200), "invalid_jsonrpc_response")

    def test_send_transaction_ack_must_match_local_signature(self):
        expected = "5" * 64
        self.assertEqual(rent._validate_send_signature(expected, expected), expected)
        with self.assertRaisesRegex(rent.ReclaimRejected, "rent_broadcast_signature_mismatch"):
            rent._validate_send_signature("different-signature", expected)
        with self.assertRaisesRegex(rent.ReclaimRejected, "rent_broadcast_signature_mismatch"):
            rent._validate_send_signature({"error": "rpc"}, expected)

    def test_signed_never_released_by_local_age(self):
        old=(datetime.now(timezone.utc)-timedelta(hours=1)).isoformat()
        self.assertTrue(rent._is_active({"status":"signed","updated_at":old}))
        self.assertFalse(rent._is_active({"status":"claimed","updated_at":old,"signature":None}))

    def test_signed_status_rechecks_without_twenty_minute_delay(self):
        old=(datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat()
        public=rent._public_status({"request_id":"request-1","status":"signed",
            "signature":"sig","items":[{}],"updated_at":old})
        self.assertEqual(public["recheckAfterSeconds"],3)
        import inspect
        source=inspect.getsource(rent._reconcile)
        self.assertNotIn("SIGNED_EXPIRY_SECONDS",source)
        self.assertIn('getBlockHeight',source)

    def test_only_close_instruction_self_destination(self):
        account,mint=row()
        items=rent._safe_items([{"value":[account]}],{mint})
        instructions=rent._instructions(items,burn=False)
        self.assertEqual(len(instructions),1)
        self.assertEqual(bytes(instructions[0].data),bytes([9]))
        self.assertEqual(str(instructions[0].accounts[1].pubkey),rent.WALLET)
        self.assertEqual(str(instructions[0].accounts[2].pubkey),rent.WALLET)


class WalletRentInventoryFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_healthy_owner_lookup_skips_program_scan(self):
        account, _ = row()
        result = {"value": [account]}
        with patch.object(rent, "_rent_rpc", new=AsyncMock(return_value=result)) as rpc:
            self.assertEqual(await rent._wallet_token_program_snapshot(TOKEN_PROGRAM), result)
        rpc.assert_awaited_once_with("getTokenAccountsByOwner", [
            rent.WALLET, {"programId": TOKEN_PROGRAM},
            {"encoding": "jsonParsed", "commitment": "confirmed"},
        ])

    async def test_filtered_fallback_keeps_funded_sibling_and_blocks_close(self):
        empty, mint = row()
        funded, _ = row("1", mint=mint)
        funded["pubkey"] = str(Pubkey.new_unique())
        with patch.object(rent, "_rent_rpc", new=AsyncMock(side_effect=[
                rent.ReclaimRejected("owner_lookup_unavailable"), [empty, funded]])) as rpc:
            snapshot = await rent._wallet_token_program_snapshot(TOKEN_PROGRAM)
        self.assertEqual(snapshot["value"], [empty, funded])
        self.assertEqual(rent._safe_items([snapshot], {mint}), [])
        rpc.assert_awaited_with("getProgramAccounts", [
            TOKEN_PROGRAM, {"encoding": "jsonParsed", "commitment": "confirmed",
                            "filters": [{"memcmp": {"offset": 32, "bytes": rent.WALLET}}, {"dataSize": 165}]},
        ])

    async def test_token_2022_fallback_does_not_filter_out_extensions(self):
        account, mint = row()
        program = rent.TOKEN_2022_PROGRAM
        account["account"]["owner"] = program
        account["account"]["data"]["parsed"]["info"]["extensions"] = [{"extension": "immutableOwner"}]
        account["pubkey"] = str(Pubkey.find_program_address(
            [bytes(Pubkey.from_string(rent.WALLET)), bytes(Pubkey.from_string(program)),
             bytes(Pubkey.from_string(mint))], Pubkey.from_string(ASSOCIATED_TOKEN_PROGRAM))[0])
        with patch.object(rent, "_rent_rpc", new=AsyncMock(side_effect=[None, [account]])) as rpc:
            snapshot = await rent._wallet_token_program_snapshot(program)
        self.assertEqual(len(rent._safe_items([snapshot], {mint})), 1)
        rpc.assert_awaited_with("getProgramAccounts", [
            program, {"encoding": "jsonParsed", "commitment": "confirmed",
                      "filters": [{"memcmp": {"offset": 32, "bytes": rent.WALLET}}, "tokenAccountState"]},
        ])

    async def test_fallback_rejects_wrong_owner_duplicate_and_malformed_records(self):
        account, _ = row()
        wrong, _ = row()
        wrong["account"]["data"]["parsed"]["info"]["owner"] = str(Pubkey.new_unique())
        for response in ([wrong], [account, account], [{}], {"value": []}):
            with patch.object(rent, "_rent_rpc", new=AsyncMock(side_effect=[
                    rent.ReclaimRejected("owner_lookup_unavailable"), response])):
                with self.assertRaisesRegex(rent.ReclaimRejected, "rent_program_account_snapshot_"):
                    await rent._wallet_token_program_snapshot(TOKEN_PROGRAM)

    async def test_failed_program_scan_cannot_persist_or_authorize_partial_inventory(self):
        async def scan(program):
            if program == rent.TOKEN_2022_PROGRAM:
                raise rent.ReclaimRejected("rent_program_account_snapshot_unavailable")
            return {"value": []}
        req = AsyncMock()
        with patch.object(rent, "_control", new=AsyncMock(return_value={
                "ok": True, "public_key": rent.WALLET, "eligible_mints": []})), patch.object(
                rent, "_wallet_token_program_snapshot", side_effect=scan), patch.object(
                rent, "_quote_batch", new=AsyncMock()) as quote:
            with self.assertRaisesRegex(rent.ReclaimRejected, "rent_program_account_snapshot_unavailable"):
                await rent._build_close_preview(123, req, include_bulk=True)
        req.assert_not_awaited()
        quote.assert_not_awaited()


class IndependentRentInventoryRpcTests(unittest.IsolatedAsyncioTestCase):
    async def test_independent_owner_method_is_used_only_after_both_shared_methods_fail(self):
        account, _ = row()
        with patch.object(rent, "_rent_rpc", new=AsyncMock(side_effect=[
            rent.ReclaimRejected("owner_unavailable"), rent.ReclaimRejected("program_unavailable")
        ])) as shared, patch.object(rent, "_rent_public_owner_snapshot",
                                    new=AsyncMock(return_value={"value": [account]})) as public:
            result = await rent._wallet_token_program_snapshot(TOKEN_PROGRAM)
        self.assertEqual(result, {"value": [account]})
        self.assertEqual([call.args[0] for call in shared.await_args_list],
                         ["getTokenAccountsByOwner", "getProgramAccounts"])
        public.assert_awaited_once_with(TOKEN_PROGRAM)

    async def test_public_snapshot_validates_full_owner_records(self):
        account, _ = row()
        body = {"result": {"context": {"slot": 12345}, "value": [account]}}
        with patch.object(rent, "_RENT_PUBLIC_RPC_LOCK", asyncio.Lock()), patch.object(
            rent, "_RENT_PUBLIC_RPC_NEXT", 0.0), patch.object(rent, "_RENT_PUBLIC_RPC_COOLDOWN", 0.0), patch(
            "sniper_execution._rpc_response_once", new=AsyncMock(return_value=(200, body, None))
        ) as rpc:
            result = await rent._rent_public_owner_snapshot(TOKEN_PROGRAM)
        self.assertEqual(result["value"], [account])
        args = rpc.await_args.args
        self.assertEqual(args[1], rent._RENT_PUBLIC_RPC_URL)
        self.assertEqual(args[2], {})
        self.assertEqual(args[3]["method"], "getTokenAccountsByOwner")
        self.assertEqual(args[3]["params"][0], rent.WALLET)

    async def test_rate_limit_is_not_retried_immediately(self):
        with patch.object(rent, "_RENT_PUBLIC_RPC_LOCK", asyncio.Lock()), patch.object(
            rent, "_RENT_PUBLIC_RPC_NEXT", 0.0), patch.object(rent, "_RENT_PUBLIC_RPC_COOLDOWN", 0.0), patch(
            "sniper_execution._rpc_response_once",
            new=AsyncMock(return_value=(429, {"error": {"code": 429}}, "120"))
        ) as rpc:
            with self.assertRaisesRegex(rent.ReclaimRejected, "rent_public_inventory_rpc_unavailable"):
                await rent._rent_public_owner_snapshot(TOKEN_PROGRAM)
            with self.assertRaisesRegex(rent.ReclaimRejected, "rent_public_inventory_rpc_cooldown"):
                await rent._rent_public_owner_snapshot(TOKEN_PROGRAM)
            self.assertGreaterEqual(rent._RENT_PUBLIC_RPC_COOLDOWN - time.monotonic(), 119)
        rpc.assert_awaited_once()


class WalletRentFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_requires_explicit_confirmation_before_any_request(self):
        req=AsyncMock()
        with self.assertRaises(rent.ReclaimRejected):
            await rent.rent_execute(42,{},req)
        req.assert_not_called()

    async def test_changed_preview_never_claims_signs_or_broadcasts(self):
        body={"confirmation":"RECLAIM EMPTY ACCOUNTS","requestId":"00000000-0000-4000-8000-000000000001","previewId":"old"}
        with patch.object(rent,"_control",new=AsyncMock(return_value={"ok":True,"request":None})) as control, patch.object(rent,"_build_close_preview",new=AsyncMock(return_value=({"canExecute":True,"previewId":"fresh"},("bundle",)))):
            with self.assertRaises(rent.ReclaimRejected):
                await rent.rent_execute(42,body,AsyncMock())
            self.assertEqual(control.await_count,1)
            self.assertEqual(control.await_args.args[2],"status")

    def test_rent_control_migration_does_not_truncate_eligible_mints(self):
        from pathlib import Path
        migration = (Path(__file__).resolve().parents[2] / "supabase" / "migrations" /
                     "20261226170000_remove_wallet_rent_eligible_mint_limit.sql")
        sql = migration.read_text(encoding="utf-8")
        self.assertIn("array_agg(mint)", sql)
        self.assertNotRegex(sql, r"ORDER BY p\.mint\s+LIMIT\s+5000")
        # Preserve every existing eligibility exclusion in the RPC.
        self.assertIn("a.status IN ('watching','buy_pending','open','sell_pending','parked')", sql)
        self.assertIn("o.status IN ('prepared','broadcasting','submitted','unknown')", sql)
        self.assertIn("b.status IN ('claimed','signed')", sql)
        self.assertIn("b.expires_at>pg_catalog.now()", sql)


if __name__=="__main__":
    unittest.main()


class WalletRentBulkRecoveryTests(unittest.TestCase):
    def test_delayed_confirmation_advances_previously_blocked_bulk_plan(self):
        plan_id = "12345678-1234-5678-1234-567812345678"
        request_id = "87654321-4321-8765-4321-876543218765"
        items = [{"rent": 1} for _ in range(16)]
        plan = {
            "id": plan_id, "telegram_id": 123, "expires": time.time() + 60,
            "lock": asyncio.Lock(), "blocked": "rent_bulk_batch_not_confirmed",
            "index": 0, "batches": [items], "pending_id": request_id,
            "attempt": 0, "fee_cap": 5, "accounts": 16, "confirmed": 0,
            "fee": 0, "net": 0, "gross": 16, "last": None,
        }
        receipt = {"requestId": request_id, "status": "confirmed",
                   "accounts": 16, "feeLamports": 1, "netLamports": 15}
        with (patch.object(rent, "_get_plan", return_value=plan),
              patch.object(rent, "rent_status", new=AsyncMock(return_value={"request": receipt})),
              patch.object(rent, "_save_plan")):
                result = asyncio.run(rent._rent_bulk_step(
                    123, {"bulkPlanId": plan_id, "batchIndex": 0}, AsyncMock()))
        self.assertEqual(result["bulk"]["status"], "complete")
        self.assertEqual(result["bulk"]["confirmedAccounts"], 16)
        self.assertEqual(plan["index"], 1)
        self.assertIsNone(plan["pending_id"])
        self.assertIsNone(plan["blocked"])


    def test_expired_bulk_batch_is_deferred_without_blocking_next_batch(self):
        import inspect
        source = inspect.getsource(rent._rent_bulk_step)
        self.assertIn('plan.setdefault("deferred", []).append', source)
        self.assertIn('plan["pending_id"] = None', source)
        self.assertIn('plan["index"] += 1', source)
        self.assertIn('_bulk_request_deferrable(request)', source)
        predicate = inspect.getsource(rent._bulk_request_deferrable)
        self.assertIn('error == EXPIRED_ERROR or not request.get("signature")', predicate)
        self.assertIn('error == "confirmed_chain_failure"', predicate)
        self.assertIn('"deferredBatches":len(deferred)', inspect.getsource(rent._bulk_state))
