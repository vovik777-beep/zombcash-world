"""Regression tests for the anonymous site-presence heartbeat controls."""
import ast
from pathlib import Path


API_PATH = Path(__file__).resolve().parents[1] / "api_server.py"
API_SOURCE = API_PATH.read_text(encoding="utf-8")
TREE = ast.parse(API_SOURCE)
FUNCTIONS = {
    node.name: node
    for node in ast.walk(TREE)
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
}


def _load_rate_limiter():
    node = FUNCTIONS["_visitor_rate_limited"]
    module = ast.Module(body=[node], type_ignores=[])
    namespace = {
        "VISITOR_HEARTBEAT_COOLDOWN_SECONDS": 8.0,
        "VISITOR_NEW_ID_WINDOW_SECONDS": 60.0,
        "VISITOR_NEW_ID_LIMIT": 300,
        "_VISITOR_LAST_HEARTBEAT": {},
        "_VISITOR_NEW_ID_TIMES": [],
    }
    exec(compile(module, str(API_PATH), "exec"), namespace)
    return namespace["_visitor_rate_limited"], namespace


def test_repeated_heartbeat_is_throttled_and_later_ping_is_allowed():
    limiter, _ = _load_rate_limiter()
    assert limiter("visitor-a", 100.0, True) is False
    assert limiter("visitor-a", 105.0, False) is True
    assert limiter("visitor-a", 109.0, False) is False


def test_new_visitor_burst_is_bounded():
    limiter, namespace = _load_rate_limiter()
    for index in range(300):
        assert limiter(f"visitor-{index}", 100.0, True) is False
    assert limiter("visitor-overflow", 100.0, True) is True
    assert len(namespace["_VISITOR_NEW_ID_TIMES"]) == 300


def test_endpoint_requires_site_origin_and_persists_only_new_ids():
    node = FUNCTIONS["website_visits"]
    source = ast.get_source_segment(API_SOURCE, node)
    assert 'request.headers.get("Origin", "") != ALLOWED_ORIGIN' in source
    assert "_visitor_rate_limited(" in source
    assert "if is_new_visitor or is_new_today:" in source
    assert "_VISITOR_PRESENCE[visitor_hash] = now" in source
    assert "save_community_data(data)" in source



def test_transient_heartbeat_cache_discards_stale_ids():
    limiter, namespace = _load_rate_limiter()
    namespace["_VISITOR_LAST_HEARTBEAT"].update({
        **{f"stale-{index}": 1.0 for index in range(20000)},
        "recent-id": 199.0,
    })
    assert limiter("new-id", 200.0, False) is False
    assert not any(key.startswith("stale-") for key in namespace["_VISITOR_LAST_HEARTBEAT"])
    assert namespace["_VISITOR_LAST_HEARTBEAT"]["recent-id"] == 199.0
