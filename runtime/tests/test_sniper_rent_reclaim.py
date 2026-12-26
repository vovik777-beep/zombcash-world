import unittest
from unittest.mock import AsyncMock, patch
from solders.pubkey import Pubkey
from solders.keypair import Keypair
from sniper_wallet_withdrawal import TOKEN_PROGRAM
from sniper_wallet_rent import _account_inventory
from sniper_rent_reclaim import (
    WALLET, _verified_account, _instructions, _verify_approved, _process_new, _reconcile, ReclaimRejected,
    TOKEN_2022_PROGRAM, ASSOCIATED_TOKEN_PROGRAM, SOL_MINT, _account_diagnostic_reasons,
)

def fixture(amount=0):
    mint=str(Keypair().pubkey())
    ata,_=Pubkey.find_program_address([bytes(Pubkey.from_string(WALLET)),bytes(Pubkey.from_string(TOKEN_2022_PROGRAM)),bytes(Pubkey.from_string(mint))],Pubkey.from_string(ASSOCIATED_TOKEN_PROGRAM))
    item={"mint":mint,"address":str(ata),"program":TOKEN_2022_PROGRAM,"amount":str(amount),"decimals":6,"rent":767350}
    if amount:item.update(position_id="x",quantity=str(amount/10**6))
    account={"owner":TOKEN_2022_PROGRAM,"executable":False,"lamports":767350,"data":{"parsed":{"type":"account","info":{"owner":WALLET,"mint":mint,"state":"initialized","isNative":False,"tokenAmount":{"amount":str(amount),"decimals":6},"extensions":[{"extension":"immutableOwner"}]}}}}
    return item,account

class ReclaimTests(unittest.TestCase):
    def test_inventory_explains_mint_excluded_from_reclaim_allowlist(self):
        item, account = fixture()
        account["data"]["parsed"]["info"]["tokenAmount"]["amount"] = "0"
        result = [{"value": [{"pubkey": item["address"], "account": account}]}]
        inventory = _account_inventory(
            result, eligible_mints=set(), tracked_mints={item["mint"]},
            safe_items=(), position_statuses={item["mint"]: ["closed"]},
        )
        row = inventory["accounts"][0]
        self.assertEqual(row["bucket"], "PROTECTED / NOT RECLAIMABLE")
        self.assertIn("mint_not_reclaim_eligible", row["diagnosticReasons"])
        self.assertFalse(row["safeToClose"])

    def test_inventory_exposes_aggregate_protection_reasons_without_account_rows(self):
        item, account = fixture()
        result = [{"value": [{"pubkey": item["address"], "account": account}]}]
        inventory = _account_inventory(
            result, eligible_mints=set(), tracked_mints={item["mint"]},
            safe_items=(), position_statuses={item["mint"]: ["open"]},
        )
        self.assertEqual(inventory["counts"]["protectedOrUnsupported"], 1)
        reasons = {row["reason"]: row["accounts"]
                   for row in inventory["counts"]["protectionReasons"]}
        self.assertEqual(reasons.get("mint_not_reclaim_eligible"), 1)
        self.assertEqual(inventory["counts"]["protectionPositionStatuses"],
                         [{"status": "open", "accounts": 1}])
        self.assertFalse(inventory["accounts"][0]["safeToClose"])

    def test_inventory_aggregate_does_not_count_parked_assets_as_protected(self):
        item, account = fixture(25)
        result = [{"value": [{"pubkey": item["address"], "account": account}]}]
        inventory = _account_inventory(
            result, eligible_mints=set(), tracked_mints={item["mint"]},
            safe_items=(), position_statuses={item["mint"]: ["open"]},
        )
        self.assertEqual(inventory["counts"]["parkedNonSolAssets"], 1)
        self.assertEqual(inventory["counts"]["protectionReasons"], [])
        self.assertEqual(inventory["counts"]["protectionPositionStatuses"], [])

    def test_diagnostics_report_native_sol_mint_as_not_reclaimable(self):
        item, account = fixture()
        item["mint"] = SOL_MINT
        reasons = _account_diagnostic_reasons(item, account)
        self.assertIn("native_sol_mint_not_reclaimable", reasons)

    def test_diagnostics_name_unsupported_token_2022_extensions(self):
        item, account = fixture()
        account["data"]["parsed"]["info"]["extensions"] = [
            {"extension": "immutableOwner"},
            {"extension": "transferFeeAmount"},
        ]
        from sniper_rent_reclaim import _account_diagnostic_reasons
        reasons = _account_diagnostic_reasons(item, account)
        self.assertIn("unsupported_extensions:transferFeeAmount", reasons)
        # Diagnostics are explanatory only; the authoritative guard still rejects.
        with self.assertRaises(ReclaimRejected):
            _verified_account(item, account, burn=False)

    def test_diagnostics_explain_authority_and_nonzero_balance(self):
        item, account = fixture(10)
        info = account["data"]["parsed"]["info"]
        info["delegate"] = str(Keypair().pubkey())
        info["closeAuthority"] = str(Keypair().pubkey())
        from sniper_rent_reclaim import _account_diagnostic_reasons
        reasons = _account_diagnostic_reasons(item, account)
        self.assertIn("token_amount_nonzero", reasons)
        self.assertIn("delegate_present", reasons)
        self.assertIn("unsupported_close_authority", reasons)

    def test_diagnostics_report_noncanonical_ata_and_program_owner_mismatch(self):
        item, account = fixture()
        item["address"] = str(Keypair().pubkey())
        account["owner"] = TOKEN_PROGRAM
        from sniper_rent_reclaim import _account_diagnostic_reasons
        reasons = _account_diagnostic_reasons(item, account)
        self.assertIn("noncanonical_ata", reasons)
        self.assertIn("token_program_owner_mismatch", reasons)

    def test_empty_close_only_pays_self(self):
        item,account=fixture()
        _verified_account(item,account,burn=False)
        [ix]=_instructions([item],burn=False)
        self.assertEqual(bytes(ix.data),b"\x09")
        self.assertEqual(str(ix.accounts[1].pubkey),WALLET)
        self.assertEqual(str(ix.accounts[2].pubkey),WALLET)
    def test_burn_close_atomic_order(self):
        item,account=fixture(1000000)
        _verified_account(item,account,burn=True)
        a,b=_instructions([item],burn=True)
        self.assertEqual(bytes(a.data),b"\x0f"+(1000000).to_bytes(8,"little")+b"\x06")
        self.assertEqual(bytes(b.data),b"\x09")
        self.assertEqual(str(b.accounts[1].pubkey),WALLET)
    def test_never_close_new_balance_or_burn_without_exact_manifest(self):
        item,account=fixture(1000000)
        with self.assertRaises(ReclaimRejected):_verified_account(item,account,burn=False)
        account["data"]["parsed"]["info"]["tokenAmount"]["amount"]="1000001"
        with self.assertRaises(ReclaimRejected):_verified_account(item,account,burn=True)
        with self.assertRaises(ReclaimRejected):_verify_approved({"batch_no":1,"kind":"burn","items":[item]})
    def test_reject_external_close_authority_or_extension(self):
        item,account=fixture()
        account["data"]["parsed"]["info"]["closeAuthority"]=str(Keypair().pubkey())
        with self.assertRaises(ReclaimRejected):_verified_account(item,account,burn=False)
        item,account=fixture()
        account["data"]["parsed"]["info"]["extensions"]=[{"extension":"transferFeeAmount"}]
        with self.assertRaises(ReclaimRejected):_verified_account(item,account,burn=False)

class AsyncReclaimTests(unittest.IsolatedAsyncioTestCase):
    async def test_batch_account_recheck_uses_shared_rpc_pool(self):
        from sniper_rent_reclaim import _accounts
        item, account = fixture()
        expected = {"value": [account]}
        with patch("sniper_execution._solana_rpc_call",
                   new=AsyncMock(return_value=expected)) as rpc:
            result = await _accounts([item])
        self.assertEqual(result, [account])
        rpc.assert_awaited_once()
        self.assertEqual(rpc.call_args.args[0], "getMultipleAccounts")

    async def test_batch_account_recheck_fails_closed_when_rpc_pool_exhausted(self):
        from sniper_rent_reclaim import _accounts
        item, _ = fixture()
        with patch("sniper_execution._solana_rpc_call",
                   new=AsyncMock(side_effect=RuntimeError("provider pool exhausted"))):
            with self.assertRaisesRegex(ReclaimRejected,
                                        "rent_account_snapshot_rpc_unavailable"):
                await _accounts([item])

    async def test_protected_position_never_fetches_signer(self):
        item,_=fixture()
        batch={"batch_no":1,"kind":"close","items":[item]}
        req=AsyncMock(return_value={"ok":False})
        with patch("sniper_rent_reclaim._rpc",new=AsyncMock()) as rpc:
            with self.assertRaisesRegex(ReclaimRejected,"ledger_protection"):
                await _process_new(batch,req)
            rpc.assert_not_called()
            self.assertEqual(req.await_count,1)

    async def test_unknown_signature_never_signs_or_broadcasts(self):
        item,_=fixture()
        batch={"batch_no":1,"kind":"close","items":[item],"signature":"test"}
        req=AsyncMock()
        with patch("sniper_rent_reclaim._rpc",new=AsyncMock(return_value={"value":[None]})) as rpc:
            self.assertFalse(await _reconcile(batch,req))
            rpc.assert_awaited_once()
            self.assertEqual(rpc.call_args.args[0],"getSignatureStatuses")
            req.assert_not_called()
