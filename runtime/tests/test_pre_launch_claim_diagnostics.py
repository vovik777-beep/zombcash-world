import asyncio
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from sniper_live_engine import _pre_launch_claim_diagnostic


ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "supabase" / "migrations" / "20261229131000_pre_launch_claim_diagnostics.sql"


class PreLaunchClaimDiagnosticRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_complete_outcome_uses_diagnostic_rpc_and_preserves_order_id(self):
        request = AsyncMock(return_value=True)
        target = {"create_id": 41, "telegram_id": 7}

        result = await _pre_launch_claim_diagnostic(
            request, target, "order_created", "order_id_present",
            action="complete", order_id="00000000-0000-0000-0000-000000000001",
            details={"status": "submitted"},
        )

        self.assertTrue(result)
        request.assert_awaited_once_with(
            "POST",
            "rpc/sniper_pre_launch_claim_complete_diagnostic",
            payload={
                "p_create_id": 41,
                "p_telegram_id": 7,
                "p_outcome": "order_created",
                "p_reason": "order_id_present",
                "p_details": {"status": "submitted"},
                "p_order_id": "00000000-0000-0000-0000-000000000001",
            },
        )

    async def test_diagnostic_write_failure_does_not_break_buy_worker(self):
        request = AsyncMock(side_effect=RuntimeError("database temporarily unavailable"))
        target = {"create_id": 41, "telegram_id": 7}

        result = await _pre_launch_claim_diagnostic(
            request, target, "preflight_error", "creator_holder_lookup_failed",
        )

        self.assertFalse(result)
        request.assert_awaited_once()

    async def test_invalid_target_does_not_issue_database_request(self):
        request = AsyncMock()
        result = await _pre_launch_claim_diagnostic(
            request, {"create_id": "invalid"}, "preflight_error", "invalid_create_id",
        )
        self.assertFalse(result)
        request.assert_not_awaited()


class PreLaunchClaimDiagnosticMigrationTests(unittest.TestCase):
    def test_latest_outcome_fields_and_rpc_functions_are_added(self):
        sql = MIGRATION.read_text(encoding="utf-8").lower()
        for field in ("last_outcome", "last_reason", "last_details", "last_outcome_at"):
            self.assertIn(f"add column if not exists {field}", sql)
        for function in (
            "sniper_pre_launch_claim_record_diagnostic",
            "sniper_pre_launch_claim_complete_diagnostic",
            "sniper_pre_launch_claim_release_diagnostic",
        ):
            self.assertIn(f"function public.{function}", sql)
            self.assertIn(f"grant execute on function public.{function}", sql)
        self.assertIn("interval '31 seconds'", sql)
        self.assertIn("completed_at is null", sql)

    def test_runtime_reports_terminal_deferred_and_error_paths(self):
        source = (ROOT / "runtime" / "sniper_live_engine.py").read_text(encoding="utf-8")
        for reason in (
            "mayhem_excluded",
            "creator_not_top20_holder",
            "creator_holder_lookup_failed",
            "preflight_deadline_exceeded",
            "stale_before_order_handoff",
            "submit_live_order_exception",
        ):
            self.assertIn(reason, source)
        self.assertIn('"order_created" if order_id else "processed_no_order"', source)
        self.assertIn('action="release"', source)


if __name__ == "__main__":
    unittest.main()
