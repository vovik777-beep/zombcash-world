import asyncio
from datetime import datetime, timezone

from sniper_discovery_feed import _load_gmgn_events


def test_all_fresh_gmgn_event_types_route_to_telegram_social_without_strategy_toggles():
    mint = "So11111111111111111111111111111111111111112"
    now = datetime.now(timezone.utc).isoformat()
    event = {
        "id": 123,
        "event_source": "gmgn_telegram",
        "event_types": ["dev_burn", "volume_burst", "dex_social_update"],
        "mint": mint,
        "source_name": "GMGN Telegram",
        "source_message_at": now,
        "received_at": now,
        "metrics": {"market_cap_usd": 25000, "price_change_5m_pct": 50.81, "price_change_1h_pct": 742.5, "price_change_6h_pct": 742.5},
        "telegram_message_id": "987",
    }
    calls = []

    async def supabase_request(method, table, *, params=None, payload=None):
        calls.append((method, table, params))
        assert method == "GET"
        assert table == "sniper_gmgn_signal_events"
        return [event]

    bucket = {}
    stats = {}
    asyncio.run(_load_gmgn_events(supabase_request, bucket, stats))

    assert len(calls) == 1
    assert "event_types" not in calls[0][2]
    assert "telegram:gmgn" in bucket[mint]["sources"]
    assert {"gmgn_signal", "gmgn_dev_burn", "gmgn_volume_burst", "gmgn_dex_social_update"} <= bucket[mint]["sources"]
    assert "telegram:gmgn" in bucket[mint]["details"]
    assert bucket[mint]["details"]["telegram:gmgn"]["event_types"] == event["event_types"]
    assert bucket[mint]["details"]["telegram:gmgn"]["metrics"]["price_change_1h_pct"] == 742.5
    assert stats["gmgn_telegram"] == 1
    assert stats["gmgn_unique_mints"] == 1
