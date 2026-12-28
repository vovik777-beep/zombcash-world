import asyncio
import time
import unittest
from unittest.mock import AsyncMock, patch

from sniper_live_engine import _pre_launch_entry_preflight


class PreLaunchCandidatePreflightTests(unittest.IsolatedAsyncioTestCase):
    async def test_parallel_preflight_returns_source_attribution_without_bypassing_guards(self):
        received_ms = int(time.time() * 1000)
        target = {
            "create_id": 7,
            "telegram_id": 8461681081,
            "mint": "11111111111111111111111111111111",
            "creation_signature": "create-signature",
            "creation_slot": 123,
            "creator": "creator-wallet",
            "attribution": {
                "event_source": "pumpdev",
                "pre_launch_received_at_ms": received_ms,
                "exclude_mayhem": False,
            },
        }
        calls = []

        async def supabase_request(method, path, payload=None):
            calls.append((method, path, payload))
            if path == "rpc/sniper_pre_launch_vertical_reversal_guard":
                return [{"action": "allow", "reason": "clear"}]
            raise AssertionError(f"unexpected RPC: {path}")

        with patch("sniper_live_engine._pre_launch_creator_is_holder",
                   new=AsyncMock(return_value=True)):
            result = await _pre_launch_entry_preflight(
                supabase_request, target, {}, asyncio.Semaphore(4)
            )

        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["attribution"]["candidate_feed"], "sniper_pre_launch_ready_targets")
        self.assertEqual(result["attribution"]["source_keys"], ["pre_launch:pumpdev"])
        self.assertEqual(result["attribution"]["source_status"], "attributed")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1], "rpc/sniper_pre_launch_vertical_reversal_guard")

    async def test_creator_holder_gate_still_blocks_and_completes_claim(self):
        received_ms = int(time.time() * 1000)
        target = {
            "create_id": 8,
            "telegram_id": 8461681081,
            "mint": "11111111111111111111111111111111",
            "creation_signature": "create-signature",
            "creation_slot": 124,
            "creator": "creator-wallet",
            "attribution": {
                "event_source": "pumpportal",
                "pre_launch_received_at_ms": received_ms,
                "exclude_mayhem": False,
            },
        }
        calls = []

        async def supabase_request(method, path, payload=None):
            calls.append(path)
            return {"ok": True}

        with patch("sniper_live_engine._pre_launch_creator_is_holder",
                   new=AsyncMock(return_value=False)):
            result = await _pre_launch_entry_preflight(
                supabase_request, target, {}, asyncio.Semaphore(4)
            )

        self.assertEqual(result["status"], "creator_not_top20")
        self.assertIn("rpc/sniper_pre_launch_claim_complete", calls)
        self.assertNotIn("rpc/sniper_pre_launch_vertical_reversal_guard", calls)


if __name__ == "__main__":
    unittest.main()
