from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[2]
MIGRATION = (ROOT / "supabase/migrations/20261228172100_sniper_vertical_reversal_chronology.sql").read_text(encoding="utf-8")
REGRESSION = (ROOT / "runtime" / "scripts" / "sniper_vertical_reversal_chronology_regression.sql").read_text(encoding="utf-8")

class VerticalReversalChronologyMigrationTests(unittest.TestCase):
    def test_all_three_signatures_are_guarded(self):
        for signature in (
            "public.sniper_live_flash_dump_mints()",
            "public.sniper_live_vertical_reversal_guard(text)",
            "public.sniper_live_vertical_reversal_guard(text,jsonb)",
        ):
            self.assertIn(signature, MIGRATION)
        self.assertIn("v_matches <> 1", MIGRATION)
        self.assertIn("refusing rewrite", MIGRATION)

    def test_descending_tape_uses_older_price_and_time(self):
        self.assertIn("lead(m.price_sol,1) OVER (ORDER BY m.event_at DESC,m.id DESC)", MIGRATION)
        self.assertIn("lead(t.price_sol) OVER (ORDER BY t.event_at DESC,t.id DESC)", MIGRATION)
        self.assertIn("lead(event_at) OVER (ORDER BY event_at DESC,seq DESC)", MIGRATION)
        self.assertIn("event_at>previous_at", MIGRATION)

    def test_new_high_and_stale_receipt_are_not_reversals(self):
        self.assertIn("latest.price_sol<stats.peak_price", MIGRATION)
        self.assertIn("x.price_sol<s.peak_price", MIGRATION)
        self.assertIn("AND latest.event_at>=pg_catalog.now()-interval '10 seconds'", MIGRATION)
        self.assertIn("recover_to_new_high", REGRESSION)
        self.assertIn("stale_tape_late_receipt", REGRESSION)

    def test_absolute_sell_floor_is_preserved_with_sell_dominance(self):
        self.assertIn("WHERE flow.sell_sol>=10.0 AND flow.sell_sol>flow.buy_sol", MIGRATION)
