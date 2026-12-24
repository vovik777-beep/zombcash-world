import os
import unittest
from unittest.mock import patch

from sniper_wallet_withdrawal import WithdrawalError, handle_withdrawal


class ManualWalletWithdrawalKillSwitchTests(unittest.IsolatedAsyncioTestCase):
    async def test_withdrawal_is_disabled_by_default_before_any_database_or_rpc_access(self):
        calls = []

        async def supabase_request(*args, **kwargs):
            calls.append((args, kwargs))
            raise AssertionError("database must not be accessed while withdrawals are disabled")

        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(WithdrawalError) as raised:
                await handle_withdrawal(
                    123,
                    {"requestId": "00000000-0000-4000-8000-000000000001",
                     "kind": "sol", "confirmation": "WITHDRAW ASSET"},
                    supabase_request,
                )

        self.assertEqual(
            raised.exception.code,
            "withdrawal_feature_disabled_pending_wallet_verification",
        )
        self.assertEqual(calls, [])

    async def test_explicit_enable_does_not_bypass_confirmation(self):
        calls = []

        async def supabase_request(*args, **kwargs):
            calls.append((args, kwargs))
            raise AssertionError("confirmation must be checked before database access")

        with patch.dict(os.environ, {"SNIPER_WALLET_WITHDRAWAL_ENABLED": "true"}):
            with self.assertRaises(WithdrawalError) as raised:
                await handle_withdrawal(123, {"kind": "sol"}, supabase_request)

        self.assertEqual(raised.exception.code, "explicit_withdrawal_confirmation_required")
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
