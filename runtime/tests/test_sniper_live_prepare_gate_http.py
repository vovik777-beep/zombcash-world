import json
from api_server import _supabase_live_prepare_gate_error


def test_only_authoritative_live_prepare_risk_gates_are_exposed():
    path = "rpc/sniper_live_order_prepare"
    for msg in ("live_max_open_positions_reached", "live_daily_loss_limit_reached"):
        raw = json.dumps({"code": "P0001", "message": msg})
        assert _supabase_live_prepare_gate_error(path, 400, raw) == msg
        assert _supabase_live_prepare_gate_error(path, 503, raw) is None
        assert _supabase_live_prepare_gate_error("rpc/other", 400, raw) is None
    assert _supabase_live_prepare_gate_error(path, 400, '{"code":"P0001","message":"arbitrary"}') is None
    assert _supabase_live_prepare_gate_error(path, 400, '{"code":"other","message":"live_daily_loss_limit_reached"}') is None
    assert _supabase_live_prepare_gate_error(path, 400, 'invalid-json') is None


def test_boost_listing_prepare_exposes_order_identity_gate_reasons():
    path = "rpc/sniper_live_boost_listing_order_prepare"
    for message in ("invalid_live_order_request", "live_order_idempotency_conflict"):
        raw = json.dumps({"code": "P0001", "message": message})
        assert _supabase_live_prepare_gate_error(path, 400, raw) == message

def test_boost_listing_prepare_exposes_only_allowlisted_gate_reasons():
    path = "rpc/sniper_live_boost_listing_order_prepare"
    messages = (
        "boost_listing_candidate_not_currently_authorized",
        "boost_listing_amount_mismatch",
        "live_max_open_positions_reached",
        "live_position_already_open",
        "live_buy_already_pending_or_unreconciled",
        "repeat_buy_not_allowed_after_loss_or_unknown",
        "live_order_exceeds_max_trade",
    )
    for message in messages:
        raw = json.dumps({"code": "P0001", "message": message})
        assert _supabase_live_prepare_gate_error(path, 400, raw) == message
        assert _supabase_live_prepare_gate_error(path, 503, raw) is None
    assert _supabase_live_prepare_gate_error(
        path, 400, json.dumps({"code": "P0001", "message": "arbitrary server text"})
    ) is None
