from pathlib import Path


def test_jupiter_auto_exit_snapshot_inherits_common_sl_tp_settings():
    migration = (
        Path(__file__).resolve().parents[1]
        / "supabase"
        / "migrations"
        / "20261230010000_jupiter_common_exit_thresholds.sql"
    ).read_text(encoding="utf-8")

    assert "'execution_route','jupiter'" in migration
    assert "'take_profit_pct',coalesce(d.take_profit_pct,10)" not in migration
    assert "'stop_loss_pct',coalesce(d.stop_loss_pct,50)" not in migration
    assert "FROM public.sniper_live_open_positions_v2() op" in migration
    assert "LEFT JOIN sniper.dex_live_settings d" in migration
    assert "'idle_exit_seconds',CASE" in migration


def test_jupiter_migration_does_not_change_other_routes_or_position_scope():
    migration = (
        Path(__file__).resolve().parents[1]
        / "supabase"
        / "migrations"
        / "20261230010000_jupiter_common_exit_thresholds.sql"
    ).read_text(encoding="utf-8")

    assert "WHEN entry.source_attribution->>'execution_route' = 'boost_listing'" in migration
    assert "WHERE p.status='open'" in migration
    assert "AND p.quantity>0" in migration
    assert "AND op.enabled IS TRUE" in migration
    assert "AND op.mode='live'" in migration
