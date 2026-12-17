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
