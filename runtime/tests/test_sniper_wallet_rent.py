"""Safety regressions: no on-chain writes or real keys in tests."""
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
    def test_only_verified_empty_accounts_from_eligible_closed_mints(self):
        good, mint = row()
        nonempty, mint2 = row("1")
        frozen, mint3 = row(state="frozen")
        not_closed, _ = row()
        bad, mint4 = row()
        bad["pubkey"] = str(Pubkey.new_unique())
        items = rent._safe_items([{"value":[good,nonempty,frozen,not_closed,bad]}], {mint,mint2,mint3,mint4})
        self.assertEqual(len(items),1)
        self.assertEqual(items[0]["address"],good["pubkey"])
        self.assertEqual(items[0]["amount"],"0")

    def test_hash_binds_amount_and_fee(self):
        account,mint=row()
        items=rent._safe_items([{"value":[account]}],{mint})
        self.assertNotEqual(rent._preview_hash(items,5000),rent._preview_hash(items,6000))
        changed=[dict(items[0],rent=items[0]["rent"]+1)]
        self.assertNotEqual(rent._preview_hash(items,5000),rent._preview_hash(changed,5000))

    def test_signed_never_released_by_local_age(self):
        old=(datetime.now(timezone.utc)-timedelta(hours=1)).isoformat()
        self.assertTrue(rent._is_active({"status":"signed","updated_at":old}))
        self.assertFalse(rent._is_active({"status":"claimed","updated_at":old,"signature":None}))

    def test_only_close_instruction_self_destination(self):
        account,mint=row()
        items=rent._safe_items([{"value":[account]}],{mint})
        instructions=rent._instructions(items,burn=False)
        self.assertEqual(len(instructions),1)
        self.assertEqual(bytes(instructions[0].data),bytes([9]))
        self.assertEqual(str(instructions[0].accounts[1].pubkey),rent.WALLET)
        self.assertEqual(str(instructions[0].accounts[2].pubkey),rent.WALLET)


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


if __name__=="__main__":
    unittest.main()
