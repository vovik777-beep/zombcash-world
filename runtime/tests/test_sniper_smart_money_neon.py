import sys
import unittest
from pathlib import Path
from datetime import datetime, timedelta, timezone

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sniper_smart_money_neon import (
    NEON_SMART_MONEY_RUNTIME_ENABLED,
    POSITION_INSERT_SQL,
    SIGNAL_INSERT_SQL,
    _fresh_signal,
    _paper_mode_enabled,
    _read_source_enabled,
    _run_paper_sweep,
    _copy_recent_signals,
    smart_money_neon_shadow_worker,
    smart_money_neon_signal_bridge_worker,
)


class SmartMoneyNeonShadowTests(unittest.TestCase):
    def test_neon_polling_and_signal_bridge_are_disabled(self):
        import asyncio
        self.assertFalse(NEON_SMART_MONEY_RUNTIME_ENABLED)
        state = {}
        asyncio.run(smart_money_neon_shadow_worker(state))
        self.assertEqual(state["smartMoneyShadowStatus"], "disabled_historical_only")
        self.assertEqual(state["smartMoneyShadowStorage"], "historical_only")

        async def forbidden_request(*args, **kwargs):
            raise AssertionError("Supabase bridge must not be called")

        asyncio.run(smart_money_neon_signal_bridge_worker(forbidden_request, state))
        self.assertEqual(state["smartMoneyNeonBridgeStatus"], "disabled_historical_only")

    def test_only_paper_mode_is_accepted(self):
        import os
        previous = os.environ.get("SMART_MONEY_SHADOW_MODE")
        try:
            os.environ["SMART_MONEY_SHADOW_MODE"] = "paper"
            self.assertTrue(_paper_mode_enabled())
            os.environ["SMART_MONEY_SHADOW_MODE"] = "live"
            self.assertFalse(_paper_mode_enabled())
        finally:
            if previous is None:
                os.environ.pop("SMART_MONEY_SHADOW_MODE", None)
            else:
                os.environ["SMART_MONEY_SHADOW_MODE"] = previous

    def test_signal_freshness_is_bounded(self):
        now = datetime.now(timezone.utc)
        self.assertTrue(_fresh_signal({
            "signature": "sig-1",
            "mint": "So11111111111111111111111111111111111111112",
            "event_at": now.isoformat(),
        }, now))
        self.assertFalse(_fresh_signal({
            "signature": "sig-old",
            "mint": "So11111111111111111111111111111111111111112",
            "event_at": (now - timedelta(seconds=181)).isoformat(),
        }, now))
        self.assertFalse(_fresh_signal({
            "signature": "sig-bad",
            "mint": "not-a-mint",
            "event_at": now.isoformat(),
        }, now))

    def test_shadow_positions_are_idempotent_and_paper_only(self):
        self.assertIn("ON CONFLICT (signal_signature) DO NOTHING", POSITION_INSERT_SQL)
        self.assertIn("'open','paper'", POSITION_INSERT_SQL)
        self.assertIn("execution_mode", POSITION_INSERT_SQL)

    def test_source_signal_copy_is_idempotent(self):
        self.assertIn("ON CONFLICT (signature) DO NOTHING", SIGNAL_INSERT_SQL)
        self.assertIn("analytics.smart_money_copy_signals", SIGNAL_INSERT_SQL)

    def test_copier_runtime_has_no_supabase_dependency(self):
        import inspect
        sweep_source = inspect.getsource(_run_paper_sweep)
        worker_source = inspect.getsource(smart_money_neon_shadow_worker)
        self.assertNotIn("supabase", sweep_source.lower())
        self.assertNotIn("supabase_request", worker_source)
        self.assertIn("analytics.smart_money_copy_signals", inspect.getsource(_copy_recent_signals))
        self.assertIn("analytics.smart_money_shadow_settings", inspect.getsource(_read_source_enabled))

    def test_supabase_access_is_confined_to_one_way_bridge(self):
        import inspect
        bridge_source = inspect.getsource(smart_money_neon_signal_bridge_worker)
        self.assertIn("supabase_request", bridge_source)
        self.assertIn("analytics.smart_money_copy_signals", bridge_source)


if __name__ == "__main__":
    unittest.main()
