from datetime import datetime, timezone
from types import SimpleNamespace

from gmgn_telegram_listener import parse_signal


def test_parse_signal_captures_distinct_5m_1h_and_6h_price_changes():
    message = SimpleNamespace(
        message=(
            "Smart money FOMO\n"
            "$TEST\n"
            "So11111111111111111111111111111111111111112\n"
            "📈 5m | 1h | 6h: 50.81% | 742.5% | 910%\n"
            "💡 MCP: $31.1K"
        ),
        date=datetime(2026, 12, 24, 14, 0, tzinfo=timezone.utc),
        chat_id=123,
        id=456,
        views=10,
        forwards=2,
    )
    chat = SimpleNamespace(title="GMGN test", username="gmgn_test")

    parsed = parse_signal(message, chat)

    assert parsed is not None
    assert parsed["metrics"]["price_change_5m_pct"] == 50.81
    assert parsed["metrics"]["price_change_1h_pct"] == 742.5
    assert parsed["metrics"]["price_change_6h_pct"] == 910.0


def test_parse_signal_keeps_5m_fallback_when_window_triplet_is_missing():
    message = SimpleNamespace(
        message=(
            "Smart money FOMO\n"
            "So11111111111111111111111111111111111111112\n"
            "5m change: +315.5%\n"
        ),
        date=datetime(2026, 12, 24, 14, 0, tzinfo=timezone.utc),
        chat_id=123,
        id=457,
        views=None,
        forwards=None,
    )
    chat = SimpleNamespace(title="GMGN test", username="gmgn_test")

    parsed = parse_signal(message, chat)

    assert parsed is not None
    assert parsed["metrics"]["price_change_5m_pct"] == 315.5
    assert parsed["metrics"]["price_change_1h_pct"] is None
    assert parsed["metrics"]["price_change_6h_pct"] is None
