from datetime import datetime, timezone

from sniper_discovery_feed import (
    _discovery_paper_candidate_is_fresh,
    _discovery_paper_entry_slots,
    _discovery_paper_exit_reason,
    _discovery_paper_mint_can_enter,
)


def test_paper_candidate_freshness_accepts_recent_observation():
    now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    candidate = {"last_seen_at": "2026-12-20T11:58:30+00:00"}
    assert _discovery_paper_candidate_is_fresh(candidate, now=now)


def test_paper_candidate_freshness_rejects_stale_missing_and_future_observations():
    now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    assert not _discovery_paper_candidate_is_fresh(
        {"last_seen_at": "2026-12-20T11:56:00+00:00"}, now=now
    )
    assert not _discovery_paper_candidate_is_fresh({}, now=now)
    assert not _discovery_paper_candidate_is_fresh(
        {"last_seen_at": "2026-12-20T12:01:00+00:00"}, now=now
    )
    assert not _discovery_paper_candidate_is_fresh(
        {"last_seen_at": "not-a-timestamp"}, now=now
    )


def test_paper_exit_reason_uses_net_pnl_thresholds():
    assert _discovery_paper_exit_reason(10.0, 10.0, 50.0) == "target"
    assert _discovery_paper_exit_reason(-50.0, 10.0, 50.0) == "stop"
    assert _discovery_paper_exit_reason(9.99, 10.0, 50.0) is None
    assert _discovery_paper_exit_reason(-49.99, 10.0, 50.0) is None



def test_paper_new_entries_require_a_successful_candidate_refresh():
    assert _discovery_paper_entry_slots(6, 2, False) == 0
    assert _discovery_paper_entry_slots(6, 2, True) == 4
    assert _discovery_paper_entry_slots(6, 6, True) == 0
    assert _discovery_paper_entry_slots(99, 0, True) == 6



def test_paper_mint_cannot_reenter_in_same_sweep_after_exit():
    assert not _discovery_paper_mint_can_enter(
        "mint-a", set(), {"mint-a"}
    )
    assert not _discovery_paper_mint_can_enter(
        "mint-a", {"mint-a"}, set()
    )
    assert _discovery_paper_mint_can_enter(
        "mint-b", set(), {"mint-a"}
    )
