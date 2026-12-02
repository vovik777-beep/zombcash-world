from sniper_boost_paper import _entry_signal, _num


def test_boost_entry_requires_positive_five_minute_momentum():
    item = {
        "priceSol": 0.000001,
        "volume5mUsd": 1200,
        "buys5m": 8,
        "sells5m": 3,
        "priceChange5mPct": 4.2,
    }
    assert _entry_signal(item, 4) is True


def test_boost_entry_rejects_sell_dominance():
    item = {
        "priceSol": 0.000001,
        "volume5mUsd": 1200,
        "buys5m": 4,
        "sells5m": 5,
        "priceChange5mPct": 4.2,
    }
    assert _entry_signal(item, 4) is False


def test_boost_entry_rejects_non_positive_price_move():
    item = {
        "priceSol": 0.000001,
        "volume5mUsd": 1200,
        "buys5m": 8,
        "sells5m": 3,
        "priceChange5mPct": 0,
    }
    assert _entry_signal(item, 4) is False


def test_boost_entry_does_not_apply_social_or_liquidity_filters():
    item = {
        "priceSol": 0.000001,
        "volume5mUsd": 10,
        "buys5m": 4,
        "sells5m": 1,
        "priceChange5mPct": 0.1,
        "hasSocials": False,
        "liquidityUsd": 1,
    }
    assert _entry_signal(item, 4) is True


def test_number_parser_rejects_nan_and_infinity():
    assert _num("NaN", 7) == 7
    assert _num("Infinity", 7) == 7
    assert _num("2.5") == 2.5
