from datetime import datetime, timedelta, timezone

from sniper_live_engine import (
    _duplicate_name_group_counts,
    _duplicate_name_stagnant_priority,
)


def _position(*, mint, symbol="NIFE", account=1001, net=-12, peak=0, idle=300, age=360):
    now = datetime.now(timezone.utc)
    return {
        "telegram_id": account,
        "mint": mint,
        "token_symbol": symbol,
        "net_pnl_pct": net,
        "peak_net_pnl_pct": peak,
        "idle_exit_seconds": idle,
        "opened_at": (now - timedelta(seconds=age)).isoformat(),
        "last_movement_at": (now - timedelta(seconds=age)).isoformat(),
        "last_mark_at": now.isoformat(),
    }


def test_duplicate_name_group_counts_distinct_mints_per_account():
    rows = [
        _position(mint="mint-a"),
        _position(mint="mint-b", symbol=" nife "),
        _position(mint="mint-a"),  # repeated row for the same mint is not a second token
        _position(mint="mint-c", account=2002),
        _position(mint="mint-d", symbol="OTHER"),
    ]

    assert _duplicate_name_group_counts(rows) == {(1001, "NIFE"): 2}


def test_duplicate_name_group_uses_name_when_symbol_is_missing():
    rows = [
        {"telegram_id": 1001, "mint": "mint-a", "token_name": "Near is for everyone"},
        {"telegram_id": 1001, "mint": "mint-b", "token_name": "near-is-for-everyone"},
    ]

    assert _duplicate_name_group_counts(rows) == {(1001, "NEARISFOREVERYONE"): 2}


def test_duplicate_name_stagnant_priority_requires_existing_idle_due_and_no_growth():
    first = _position(mint="mint-a")
    second = _position(mint="mint-b")
    counts = _duplicate_name_group_counts([first, second])
    now = datetime.now(timezone.utc)

    assert _duplicate_name_stagnant_priority(first, now, counts) is True
    assert _duplicate_name_stagnant_priority(
        _position(mint="mint-a", net=1), now, counts
    ) is False
    assert _duplicate_name_stagnant_priority(
        _position(mint="mint-a", peak=5.1), now, counts
    ) is False
    assert _duplicate_name_stagnant_priority(
        _position(mint="mint-a", age=120), now, counts
    ) is False


def test_single_mint_never_gets_duplicate_name_priority():
    row = _position(mint="mint-a")
    assert _duplicate_name_stagnant_priority(
        row, datetime.now(timezone.utc), _duplicate_name_group_counts([row])
    ) is False
