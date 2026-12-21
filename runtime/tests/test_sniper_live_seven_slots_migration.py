from pathlib import Path
import unittest


MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "supabase"
    / "migrations"
    / "20261221144349_sniper_live_seven_slots.sql"
).read_text(encoding="utf-8")


class SniperLiveSevenSlotsMigrationTests(unittest.TestCase):
    def test_capacity_change_is_scoped_to_the_known_operator_order(self):
        self.assertIn("57103987-9c6f-4d0a-a719-832df58b8e64", MIGRATION)
        self.assertIn("WHERE id = v_order_id", MIGRATION)
        self.assertIn("WHERE telegram_id = v_telegram_id", MIGRATION)

    def test_capacity_change_only_moves_from_six_to_seven(self):
        self.assertIn("v_current_limit = 7", MIGRATION)
        self.assertIn("v_current_limit IS DISTINCT FROM 6", MIGRATION)
        self.assertIn("SET max_open_positions = 7", MIGRATION)
        self.assertIn("AND max_open_positions = 6", MIGRATION)

    def test_migration_fails_closed_when_owner_or_settings_are_unverified(self):
        self.assertIn("could_not_resolve_sniper_owner_for_seven_position_cap", MIGRATION)
        self.assertIn("unexpected_sniper_position_cap", MIGRATION)
        self.assertIn("sniper_seven_position_cap_update_failed", MIGRATION)


if __name__ == "__main__":
    unittest.main()
