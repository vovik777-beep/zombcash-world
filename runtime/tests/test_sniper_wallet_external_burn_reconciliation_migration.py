from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_external_wallet_burn_reconciliation_is_audited_and_fail_closed():
    migration = (ROOT / "supabase" / "migrations" /
                 "20261231143000_sniper_external_wallet_burn_reconciliation.sql").read_text(encoding="utf-8")
    assert "wallet_external_burn_events" in migration
    assert "UNIQUE (wallet_id, signature, mint)" in migration
    assert "wt.signature = p_signature" in migration
    assert "wt.slot = p_chain_slot" in migration
    assert "external_burn_sell_reconciliation_pending" in migration
    assert "p_burned_quantity = v_tracked_quantity" in migration
    assert "realized_proceeds_sol" in migration
    assert "close_reason = 'external_wallet_burn_reconciled'" in migration
    assert "status IN ('open', 'parked', 'closing')" in migration
    assert "REVOKE ALL ON FUNCTION" in migration
    assert "GRANT EXECUTE ON FUNCTION" in migration
