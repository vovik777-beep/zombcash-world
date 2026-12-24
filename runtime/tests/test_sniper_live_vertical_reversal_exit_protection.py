from pathlib import Path
import unittest


MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "supabase"
    / "migrations"
    / "20261224140000_vertical_reversal_interleaved_ticks.sql"
).read_text(encoding="utf-8")


class VerticalReversalInterleavedTicksTests(unittest.TestCase):
    def test_requires_a_100_percent_post_entry_run_up_in_60_seconds(self):
        self.assertIn("interval '60 seconds'", MIGRATION)
        self.assertIn("stats.peak_price>=stats.first_price*2.0", MIGRATION)

    def test_counts_repeated_down_ticks_even_with_interleaved_buys(self):
        self.assertIn("t.rn<=6", MIGRATION)
        self.assertIn("t.price_sol<t.previous_price", MIGRATION)
        self.assertIn("reversals.down_ticks>=3", MIGRATION)
        self.assertIn("Small BUY", MIGRATION)
        self.assertIn("grind.gentle_up_ticks>=6", MIGRATION)
        self.assertIn("fade.fading_ticks>=2", MIGRATION)
        updated_block = MIGRATION.split("v_new text := $new$", 1)[1].split("$new$;", 1)[0]
        self.assertIn("p.mint <> '6cCBF9gtyp3c6VmyxUWzETk3yFmxhjvPm15cxicfpump'", updated_block)

    def test_has_no_minimum_pullback_gate(self):
        updated_block = MIGRATION.split("v_new text := $new$", 1)[1].split("$new$;", 1)[0]
        self.assertNotIn("latest.price_sol<=stats.peak_price*0.9975", updated_block)

    def test_preserves_existing_flash_dump_and_ten_percent_drawdown_guards(self):
        self.assertIn("WHERE flow.sell_sol>=10.0", MIGRATION)
        self.assertIn("max(m.price_sol)*0.90", MIGRATION)


if __name__ == "__main__":
    unittest.main()
