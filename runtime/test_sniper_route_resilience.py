"""Regression tests for shared swap-route construction and provider throttling."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from sniper_execution import (  # noqa: E402
    _jupiter_rate_limit_delay,
    build_pumpportal_trade_request,
)


PUBLIC_KEY = "11111111111111111111111111111111"
MINT = "So11111111111111111111111111111111111111112"


def _request(pool: str = "auto") -> dict:
    return build_pumpportal_trade_request(
        public_key=PUBLIC_KEY,
        mint=MINT,
        side="sell",
        amount=1000,
        max_slippage_bps=300,
        priority_fee_sol=0.000001,
        pool=pool,
    )


def test_sell_auto_is_an_explicit_route_not_default_pump() -> None:
    request = _request("auto")
    assert request["pool"] == "auto"
    assert request["denominatedInSol"] == "false"


def test_buy_keeps_the_existing_default_pool_payload() -> None:
    request = build_pumpportal_trade_request(
        public_key=PUBLIC_KEY,
        mint=MINT,
        side="buy",
        amount=0.01,
        max_slippage_bps=300,
        priority_fee_sol=0.000001,
    )
    assert "pool" not in request
    assert request["denominatedInSol"] == "true"


def test_documented_pumpportal_pools_are_accepted() -> None:
    for pool in ("pump", "pump-amm", "raydium", "raydium-cpmm", "launchlab", "bonk", "auto"):
        assert _request(pool)["pool"] == pool


def test_unknown_pumpportal_pool_is_rejected() -> None:
    try:
        _request("unsupported-pool")
    except ValueError as exc:
        assert str(exc) == "invalid_trade_pool"
    else:
        raise AssertionError("unsupported pool must not be sent to the provider")


def test_jupiter_retry_after_header_is_honored() -> None:
    assert _jupiter_rate_limit_delay({"Retry-After": "7"}) == 7


def test_jupiter_rate_limit_reset_header_is_honored() -> None:
    # The reset header is an absolute Unix timestamp; choose a point far enough
    # in the future that the small scheduling cushion is deterministic.
    import time

    reset = str(time.time() + 12)
    delay = _jupiter_rate_limit_delay({"x-ratelimit-reset": reset})
    assert 11.5 <= delay <= 12.5


def test_jupiter_uses_safe_default_backoff_without_headers() -> None:
    assert _jupiter_rate_limit_delay({}) == 30.0
