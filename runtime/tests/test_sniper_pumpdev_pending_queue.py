import unittest

from sniper_launch_feed import (
    PUMPDEV_PENDING_MINT_LIMIT,
    _pumpdev_pending_add,
    _pumpdev_pending_take,
)


class PumpDevFreshLaunchQueueTests(unittest.TestCase):
    def test_newest_launch_is_subscribed_before_older_backlog(self):
        pending = []
        for index in range(5):
            _pumpdev_pending_add(pending, f"mint-{index}", 1_000 + index, 1_000 + index)
        self.assertEqual(_pumpdev_pending_take(pending, 1_010), ("mint-4", 1_004))
        self.assertEqual(_pumpdev_pending_take(pending, 1_010), ("mint-3", 1_003))

    def test_queue_is_bounded_and_keeps_the_freshest_mints(self):
        pending = []
        for index in range(PUMPDEV_PENDING_MINT_LIMIT + 10):
            _pumpdev_pending_add(pending, f"mint-{index}", 2_000 + index, 2_000 + index)
        self.assertEqual(len(pending), PUMPDEV_PENDING_MINT_LIMIT)
        self.assertEqual(pending[0][0], "mint-10")
        self.assertEqual(pending[-1][0], f"mint-{PUMPDEV_PENDING_MINT_LIMIT + 9}")

    def test_expired_entries_are_discarded(self):
        pending = [("expired", 1_000), ("fresh", 59_000)]
        self.assertEqual(_pumpdev_pending_take(pending, 61_001), ("fresh", 59_000))
        self.assertIsNone(_pumpdev_pending_take(pending, 61_001))

    def test_duplicate_mint_is_refreshed_not_duplicated(self):
        pending = [("same", 1_000), ("other", 1_100)]
        _pumpdev_pending_add(pending, "same", 1_500, 1_500)
        self.assertEqual([mint for mint, _ in pending].count("same"), 1)
        self.assertEqual(_pumpdev_pending_take(pending, 1_500), ("same", 1_500))


if __name__ == "__main__":
    unittest.main()
