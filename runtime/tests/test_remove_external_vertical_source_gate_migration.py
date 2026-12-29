from pathlib import Path


def test_external_source_300pct_vertical_gate_is_removed():
    migration = (
        Path(__file__).resolve().parents[1]
        / "supabase"
        / "migrations"
        / "20261230020000_remove_external_vertical_source_gate.sql"
    ).read_text(encoding="utf-8")

    assert "source_nodes AS" in migration  # guarded old-definition match
    assert "source_spike.triggered AS source_triggered" in migration
    assert "recent_source_reported_300pct_plus_5m_or_1h_runup" in migration
    assert "Vertical guard rewrite validation failed" in migration


def test_other_vertical_guard_protections_are_preserved():
    migration = (
        Path(__file__).resolve().parents[1]
        / "supabase"
        / "migrations"
        / "20261230020000_remove_external_vertical_source_gate.sql"
    ).read_text(encoding="utf-8")

    assert "entry_price_4x_from_first_independent_buy" in migration
    assert "post_spike_momentum_fade" in migration
    assert "decision.entry_triggered OR decision.tape_triggered" in migration
    assert "p_source_details" in migration
    assert "position('emergency_exit' IN v_definition)=0" in migration
