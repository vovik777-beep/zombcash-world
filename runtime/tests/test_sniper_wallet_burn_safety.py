from pathlib import Path


ROOT = Path(__file__).parents[1]


def test_burn_is_not_restricted_by_live_or_paper_mode():
    module = (ROOT / "sniper_wallet_burn.py").read_text(encoding="utf-8")
    migration = (ROOT / "supabase" / "migrations" / "20261220210000_sniper_wallet_parked_burn.sql").read_text(encoding="utf-8")
    assert "pause_live_sniper_before_burn" not in module
    assert "pause_live_sniper_before_burn" not in migration
    assert "sniper_user_settings_get" not in module


def test_burn_amount_must_equal_tracked_parked_quantity():
    module = (ROOT / "sniper_wallet_burn.py").read_text(encoding="utf-8")
    migration = (ROOT / "supabase" / "migrations" / "20261220210000_sniper_wallet_parked_burn.sql").read_text(encoding="utf-8")
    assert "amount_raw = ledger_raw" in module
    assert "chain_raw < ledger_raw" in module
    assert "p_amount_raw <> v_position.quantity * power(10::numeric, p_decimals)" in migration
    assert "parked_burn_must_equal_tracked_quantity" in migration


def test_untracked_wallet_surplus_is_never_burned():
    module = (ROOT / "sniper_wallet_burn.py").read_text(encoding="utf-8")
    assert "amount_raw = min(chain_raw, ledger_raw)" not in module
    assert "never any untracked surplus in the wallet" in module


def test_unknown_sell_preflight_never_authorizes_burn():
    module = (ROOT / "sniper_wallet_burn.py").read_text(encoding="utf-8")
    assert 'if str(exc) == "live_sell_no_safe_chunk":' in module
    assert 'raise BurnError("sell_route_check_inconclusive")' in module or 'sell_route_check_inconclusive:' in module
    assert 'raise BurnError("safe_sell_route_available")' in module


def test_finalize_requires_same_parked_position_and_exact_quantity():
    migration = (ROOT / "supabase" / "migrations" / "20261220210000_sniper_wallet_parked_burn.sql").read_text(encoding="utf-8")
    finalize = migration.split("create or replace function public.sniper_wallet_burn_finalize(", 1)[1].split(
        "create or replace function public.sniper_wallet_burn_status(", 1
    )[0]
    assert "parked_position_changed_before_burn_finalize" in finalize
    assert "parked_position_quantity_changed_before_burn_finalize" in finalize
    assert "parked_position_finalize_update_failed" in finalize
    assert "if not found then" in finalize
    assert "v_expected_raw <> v_row.amount_raw" in finalize


def test_sell_preflight_uses_keyword_only_live_engine_contract():
    module = (ROOT / "sniper_wallet_burn.py").read_text(encoding="utf-8")
    assert "telegram_id=int(telegram_id)" in module
    assert "mint=mint" in module
    assert "remaining=amount" in module


def test_database_advisory_locks_serialize_burns_orders_and_withdrawals():
    migration = (ROOT / "supabase" / "migrations" / "20261220210000_sniper_wallet_parked_burn.sql").read_text(encoding="utf-8")
    claim = migration.split("create or replace function public.sniper_wallet_burn_claim(", 1)[1].split(
        "create or replace function public.sniper_wallet_burn_update(", 1
    )[0]
    order_trigger = migration.split("create or replace function public.sniper_block_orders_during_parked_burn()", 1)[1].split(
        "drop trigger if exists sniper_block_orders_during_parked_burn", 1
    )[0]
    withdrawal_trigger = migration.split("create or replace function public.sniper_block_withdrawals_during_parked_burn()", 1)[1].split(
        "drop trigger if exists sniper_block_withdrawals_during_parked_burn", 1
    )[0]
    wallet_lock = "'sniper-wallet:'"
    mint_lock = "'sniper-wallet-mint:'"
    assert wallet_lock in claim and mint_lock in claim
    assert wallet_lock in order_trigger and mint_lock in order_trigger
    assert wallet_lock in withdrawal_trigger
    assert "pg_advisory_xact_lock" in claim
    assert claim.index("for update") < claim.index("pg_advisory_xact_lock")
    assert "pg_advisory_xact_lock" in order_trigger
    assert "pg_advisory_xact_lock" in withdrawal_trigger
    assert "before insert or update of wallet_id, mint, status on sniper.live_orders" in migration
    assert "before insert or update of wallet_id, status on sniper.wallet_withdrawals" in migration


def test_wallet_api_enables_burn_only_after_successful_server_reconciliation():
    api = (ROOT / "api_server.py").read_text(encoding="utf-8")
    balance = api.split("async def sniper_wallet_balance(request):", 1)[1].split(
        "async def _sniper_enrich_wallet_activity(", 1
    )[0]
    assert "burn_available = False" in balance
    assert "burn_available = isinstance(burn_rows, list)" in balance
    assert '"burnAvailable": burn_available' in balance


def test_burn_capability_fails_closed_on_malformed_status_rpc_response():
    module = (ROOT / "sniper_wallet_burn.py").read_text(encoding="utf-8")
    reconcile = module.split("async def reconcile_burn_status(", 1)[1].split(
        "async def handle_parked_burn(", 1
    )[0]
    assert reconcile.count('raise BurnError("burn_status_response_invalid")') == 2


def test_burn_rejects_tracked_quantity_beyond_mint_precision():
    module = (ROOT / "sniper_wallet_burn.py").read_text(encoding="utf-8")
    migration = (ROOT / "supabase" / "migrations" / "20261220210000_sniper_wallet_parked_burn.sql").read_text(encoding="utf-8")
    assert module.count('raise BurnError("parked_position_quantity_exceeds_token_precision")') == 3
    assert "scaled_quantity != scaled_quantity.to_integral_value()" in module
    assert "p_amount_raw <> v_position.quantity * power(10::numeric, p_decimals)" in migration
    assert "v_expected_raw := v_position.quantity * power(10::numeric, v_row.decimals);" in migration


def test_parked_burn_precondition_conflicts_return_http_409():
    api = (ROOT / "api_server.py").read_text(encoding="utf-8")
    route = api.split("async def sniper_wallet_parked_burn(request):", 1)[1].split(
        "async def ", 1
    )[0]
    for code in (
        "confirmed_balance_below_tracked_parked_quantity",
        "confirmed_balance_changed_repeat_preflight",
        "parked_position_quantity_exceeds_token_precision",
        "pending_wallet_withdrawal_reconciliation_required",
        "insufficient_sol_for_burn_fee_and_reserve",
    ):
        assert f'"{code}"' in route
    assert "status = 409 if code in {" in route

def test_burn_requires_conclusive_sell_route_checks():
    burn = (ROOT / "sniper_wallet_burn.py").read_text(encoding="utf-8")
    engine = (ROOT / "sniper_live_engine.py").read_text(encoding="utf-8")
    preflight = burn.split("async def _preflight_no_safe_sell(", 1)[1].split(
        "async def reconcile_burn_status(", 1
    )[0]
    assert "require_conclusive_routes=True" in preflight
    assert "route_check_inconclusive = True" in engine
    assert 'live_sell_route_check_inconclusive' in engine
    assert 'route_check_inconclusive_reasons.append' in engine
    assert 'sell_route_check_inconclusive' in preflight
    assert 'safe_detail = re.sub' in preflight

def test_burn_does_not_treat_provider_http_errors_as_proof_of_no_route():
    engine = (ROOT / "sniper_live_engine.py").read_text(encoding="utf-8")
    route_check = engine.split("async def _prepare_safe_live_sell_chunk(", 1)[1].split(
        "async def _submit_live_sell_in_chunks(", 1
    )[0]
    assert '"no_route"' in route_check
    assert '"insufficient_liquidity"' in route_check
    assert 'route_detail = "http_400"' in route_check
    assert 'route_detail = "http_5xx"' in route_check
    assert '"http_400"' not in route_check.split("definitive_no_route = any", 1)[1].split("))", 1)[0]
    assert 'if "rate_limited" in error_text or "http_429" in error_text or "429" in error_text:' in route_check

def test_burn_preflight_bypasses_only_the_mint_exit_backoff():
    burn = (ROOT / "sniper_wallet_burn.py").read_text(encoding="utf-8")
    engine = (ROOT / "sniper_live_engine.py").read_text(encoding="utf-8")
    preflight = burn.split("async def _preflight_no_safe_sell(", 1)[1].split(
        "async def reconcile_burn_status(", 1
    )[0]
    prepare = engine.split("async def _prepare_safe_live_sell_chunk(", 1)[1].split(
        "async def _submit_live_sell_in_chunks(", 1
    )[0]
    assert "bypass_preflight_cooldown=True" in preflight
    assert "if not bypass_preflight_cooldown and _live_sell_preflight_cooldown_active" in prepare
    assert "require_conclusive_routes=True" in preflight

def test_burn_diagnostics_preserve_only_allowlisted_provider_error_codes():
    engine = (ROOT / "sniper_live_engine.py").read_text(encoding="utf-8")
    route_check = engine.split("async def _prepare_safe_live_sell_chunk(", 1)[1].split(
        "async def _submit_live_sell_in_chunks(", 1
    )[0]
    assert 're.fullmatch(r"(?:pumpportal|jupiter|shrine|solana)_[a-z0-9_]{1,72}", error_text)' in route_check
    assert "route_detail = error_text" in route_check
    assert "type(exc).__name__.lower()" in route_check


def test_read_only_burn_preflight_never_claims_or_broadcasts():
    module = (ROOT / "sniper_wallet_burn.py").read_text(encoding="utf-8")
    preflight = module.split("async def handle_parked_burn_preflight(", 1)[1]
    assert "sniper_wallet_burn_claim" not in preflight
    assert "sniper_wallet_burn_update" not in preflight
    assert '"sendTransaction"' not in preflight
    assert '"broadcasted": False' in preflight
    assert '"status": "burn_ready"' in preflight
    assert '"status": "sell_available"' in preflight
    assert '"status": "check_inconclusive"' in preflight


def test_burn_preflight_endpoint_is_separate_and_authenticated():
    api = (ROOT / "api_server.py").read_text(encoding="utf-8")
    route = api.split("async def sniper_wallet_parked_burn_preflight(request):", 1)[1].split(
        "async def ", 1
    )[0]
    assert 'request.headers.get("Origin", "") != ALLOWED_ORIGIN' in route
    assert "_read_survivor_session(request)" in route
    assert '"broadcasted": False' in route
    assert 'app.router.add_post("/api/sniper/wallet/parked-burn-preflight", sniper_wallet_parked_burn_preflight)' in api


def test_nonzero_token_burn_is_disabled_by_asset_preservation_policy():
    module = (ROOT / "sniper_wallet_burn.py").read_text(encoding="utf-8")
    assert "BURN_ENABLED = False" in module
    assert "BURN_DISABLED_CODE = \"nonzero_token_burn_disabled_asset_preservation_policy\"" in module
    for name in ("handle_parked_burn", "handle_parked_burn_preflight"):
        body = module.split(f"async def {name}(", 1)[1]
        guard = body.index("if not BURN_ENABLED:")
        blocked = body.index("raise BurnError(BURN_DISABLED_CODE)")
        first_validation = body.index("if not isinstance(body, dict)")
        assert guard < blocked < first_validation


def test_wallet_balance_never_advertises_burn_as_available():
    api = (ROOT / "api_server.py").read_text(encoding="utf-8")
    balance = api.split("async def sniper_wallet_balance(request):", 1)[1].split(
        "async def _sniper_enrich_wallet_activity(", 1
    )[0]
    assert 'burn_available = False' in balance
    assert 'nonzero_token_burn_disabled_asset_preservation_policy' in balance
