"""Regression tests for the Sniper dashboard's indexable wallet-history cutoff.

PostgreSQL block_time is an integer Unix-second value. The optimized predicate
must select exactly the same rows as to_timestamp(block_time) > baseline_at.
"""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import unittest


EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def integer_epoch_floor(value: datetime) -> int:
    """Exact floor(epoch(value)) without floating-point timestamp rounding."""
    delta = value - EPOCH
    total_microseconds = (
        (delta.days * 86_400 + delta.seconds) * 1_000_000
        + delta.microseconds
    )
    return total_microseconds // 1_000_000


def old_predicate(block_time: int, baseline_at: datetime) -> bool:
    return EPOCH + timedelta(seconds=block_time) > baseline_at


def optimized_predicate(block_time: int, baseline_at: datetime) -> bool:
    return block_time > integer_epoch_floor(baseline_at)


class WalletHistoryCutoffTests(unittest.TestCase):
    def test_equivalence_at_exact_and_fractional_second_boundaries(self):
        baselines = [
            EPOCH,
            EPOCH + timedelta(seconds=1),
            EPOCH + timedelta(seconds=1, microseconds=1),
            EPOCH + timedelta(seconds=1, microseconds=500_000),
            EPOCH + timedelta(seconds=1, microseconds=999_999),
            EPOCH - timedelta(microseconds=1),
            EPOCH - timedelta(seconds=2, microseconds=1),
            datetime(2026, 12, 20, 12, 34, 56, 789123, tzinfo=timezone.utc),
        ]
        for baseline in baselines:
            cutoff = integer_epoch_floor(baseline)
            for block_time in range(cutoff - 3, cutoff + 5):
                with self.subTest(baseline=baseline.isoformat(), block_time=block_time):
                    self.assertEqual(
                        old_predicate(block_time, baseline),
                        optimized_predicate(block_time, baseline),
                    )

    def test_equivalence_for_many_microsecond_offsets(self):
        # Exercise every fractional-microsecond boundary within several seconds.
        for micros in range(0, 1_000_000, 997):
            baseline = EPOCH + timedelta(seconds=1234, microseconds=micros)
            cutoff = integer_epoch_floor(baseline)
            for block_time in range(cutoff - 1, cutoff + 3):
                self.assertEqual(
                    old_predicate(block_time, baseline),
                    optimized_predicate(block_time, baseline),
                    (baseline, block_time),
                )

    def test_migration_uses_indexable_integer_predicate(self):
        migration = (
            Path(__file__).resolve().parents[2]
            / "supabase"
            / "migrations"
            / "20261220120000_sniper_dashboard_wallet_history_index_predicate.sql"
        ).read_text(encoding="utf-8")
        self.assertIn(
            "t.block_time > pg_catalog.floor(pg_catalog.extract(epoch FROM b.baseline_at))::bigint",
            migration,
        )
        self.assertIn(
            "SELECT pg_catalog.to_timestamp(t.block_time), t.net_lamports",
            migration,
        )
        self.assertNotIn(
            "AND pg_catalog.to_timestamp(t.block_time) > b.baseline_at",
            migration,
        )


if __name__ == "__main__":
    unittest.main()
