from types import SimpleNamespace

from api_server import _gmgn_filter_event_types, _sniper_discovery_source_defaults


def _request(sources):
    return SimpleNamespace(app={
        "sniper_feed_state": {
            "discoverySourceSettings": {
                "telegram_social": {"enabled": True, "sources": sources}
            }
        }
    })


def test_gmgn_signal_switches_default_to_enabled():
    sources = _sniper_discovery_source_defaults()["telegram_social"]["sources"]
    assert sources["gmgn_telegram"] is True
    assert sources["gmgn_signal_kol_buy"] is True
    assert sources["gmgn_signal_smart_money_fomo"] is True


def test_disabled_gmgn_category_is_removed_without_dropping_enabled_categories():
    row = {"event_types": ["kol_buy", "smart_money_fomo", "volume_burst"]}
    request = _request({"gmgn_signal_kol_buy": False})

    assert _gmgn_filter_event_types(request, row) is True
    assert row["event_types"] == ["smart_money_fomo", "volume_burst"]


def test_event_is_dropped_when_all_its_gmgn_categories_are_disabled():
    row = {"event_types": ["kol_buy", "cto"]}
    request = _request({
        "gmgn_signal_kol_buy": False,
        "gmgn_signal_cto": False,
    })

    assert _gmgn_filter_event_types(request, row) is False
    assert row["event_types"] == []


def test_unknown_legacy_event_type_is_preserved():
    row = {"event_types": ["legacy_signal"]}
    request = _request({})

    assert _gmgn_filter_event_types(request, row) is True
    assert row["event_types"] == ["legacy_signal"]
