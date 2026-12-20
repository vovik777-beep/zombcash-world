from datetime import datetime, timezone

from sniper_discovery_feed import _remember


def test_remember_stamps_each_source_observation_independently():
    bucket = {}
    mint = "So11111111111111111111111111111111111111112"

    _remember(bucket, mint, "dex_latest_boost", {"amount": 10})

    detail = bucket[mint]["details"]["dex_latest_boost"]
    observed_at = datetime.fromisoformat(detail["observed_at"])
    assert observed_at.tzinfo is not None
    assert observed_at.utcoffset() == timezone.utc.utcoffset(observed_at)
    assert detail["amount"] == 10


def test_remember_does_not_replace_newer_telegram_message_with_older_one():
    bucket = {}
    mint = "So11111111111111111111111111111111111111112"
    newer = "2026-12-20T12:00:00+00:00"
    older = "2026-12-20T11:59:00+00:00"

    _remember(bucket, mint, "telegram:example", {"source_message_at": newer, "excerpt": "new"})
    first = dict(bucket[mint]["details"]["telegram:example"])
    _remember(bucket, mint, "telegram:example", {"source_message_at": older, "excerpt": "old"})

    assert bucket[mint]["details"]["telegram:example"] == first
