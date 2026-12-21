from pathlib import Path
import unittest


RUNTIME = Path(__file__).resolve().parents[1]
MIGRATION = (
    RUNTIME / "supabase" / "migrations"
    / "20261221150000_sniper_live_drain_on_stop.sql"
)


class LiveDrainOnStopMigrationTests(unittest.TestCase):
    def test_stop_settings_keep_live_armed_only_while_positions_or_orders_remain(self):
        sql = MIGRATION.read_text(encoding="utf-8").lower()
        self.assertIn("sniper_user_settings_set_v6", sql)
        self.assertIn("sniper_user_settings_set_v5", sql)
        self.assertIn("p_enabled is false", sql)
        self.assertIn("p.status in ('buy_pending', 'open', 'sell_pending', 'parked')", sql)
        self.assertIn("o.status in ('prepared', 'broadcasting', 'submitted', 'unknown')", sql)
        self.assertIn("o.status = 'confirmed'", sql)
        self.assertIn("not exists (", sql)
        self.assertIn("'draining'", sql)
        self.assertIn("live_positions_must_be_closed_before_mode_change", sql)

    def test_open_and_parked_exit_snapshots_ignore_enabled_but_require_live_armed(self):
        sql = MIGRATION.read_text(encoding="utf-8").lower()
        auto_exit = sql.split(
            "create or replace function public.sniper_live_auto_exit_positions()", 1
        )[1].split("$function$;", 1)[0]
        parked = sql.split(
            "create or replace function public.sniper_live_parked_recovery_candidates()", 1
        )[1].split("$function$;", 1)[0]
        self.assertIn("op.live_armed is true", auto_exit)
        self.assertNotIn("op.enabled is true", auto_exit)
        self.assertIn("s.live_armed is true", parked)
        self.assertNotIn("s.enabled is true", parked)

    def test_finalizer_waits_for_positions_and_unresolved_orders(self):
        sql = MIGRATION.read_text(encoding="utf-8").lower()
        finalizer = sql.split(
            "create or replace function public.sniper_live_finalize_drained_users()", 1
        )[1]
        self.assertIn("s.enabled is false", finalizer)
        self.assertIn("s.live_armed is true", finalizer)
        self.assertIn("p.status in ('buy_pending', 'open', 'sell_pending', 'parked')", finalizer)
        self.assertIn("o.status in ('prepared', 'broadcasting', 'submitted', 'unknown')", finalizer)
        self.assertIn("o.status = 'confirmed'", finalizer)
        self.assertIn("live_armed = false", finalizer)

    def test_runtime_uses_drain_aware_settings_and_keeps_parked_recovery_alive(self):
        api = (RUNTIME / "api_server.py").read_text(encoding="utf-8")
        engine = (RUNTIME / "sniper_live_engine.py").read_text(encoding="utf-8")
        lifecycle = (RUNTIME / "sniper_live_lifecycle.py").read_text(encoding="utf-8")
        feed = (RUNTIME / "sniper_launch_feed.py").read_text(encoding="utf-8")
        self.assertIn("rpc/sniper_user_settings_set_v6", api)
        self.assertIn('"draining": bool(result.get("draining"', api)
        parked_worker = engine.split(
            "async def parked_position_recovery_worker", 1
        )[1].split("LIVE_DEX_MAX_IN_FLIGHT", 1)[0]
        self.assertIn('settings.get("live_armed") is not True', parked_worker)
        self.assertNotIn('or settings.get("enabled") is not True', parked_worker)
        self.assertIn("wake_event=live_drain_wake", feed)
        self.assertIn("live_drain_wake.set()", feed)
        self.assertIn("rpc/sniper_live_finalize_drained_users", lifecycle)


if __name__ == "__main__":
    unittest.main()
