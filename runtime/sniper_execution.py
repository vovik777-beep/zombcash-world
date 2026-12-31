"""Server-side PumpPortal Local transaction signer.

This module only exposes an execution primitive. It is not started automatically.
Callers must enforce the user's authenticated live-mode opt-in, daily loss limits,
position limits, idempotency, and an explicit global SNIPER_LIVE_TRADING_ENABLED flag.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import json
import math
import os
import re
import time
import threading
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout, ClientConnectorSSLError, ClientConnectorCertificateError
from sniper_lp_guard import LP_GUARD, LOCKED as LP_LOCKED, UNLOCKED as LP_UNLOCKED, is_pumpfun_mint
from solders.keypair import Keypair
from solders.pubkey import Pubkey
from solders.message import Message, MessageV0, MessageHeader, to_bytes_versioned
from solders.hash import Hash
from solders.instruction import CompiledInstruction
from solders.transaction import VersionedTransaction
from solders.signature import Signature
from solders.address_lookup_table_account import AddressLookupTable, ID as ADDRESS_LOOKUP_TABLE_PROGRAM_ID

log = logging.getLogger("zombcash.sniper.execution")
MINT_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
PUMPPORTAL_LOCAL_URL = "https://pumpportal.fun/api/trade-local"

def _pumpportal_trade_local_url() -> tuple[str, bool]:
    """Build the official Local API URL; Lightning API keys do not belong here."""
    url = os.getenv("PUMPPORTAL_TRADE_LOCAL_URL", PUMPPORTAL_LOCAL_URL).strip()
    parsed = urlsplit(url)
    if (parsed.hostname or "").lower() in {"pumpportal.fun", "www.pumpportal.fun"}:
        # /api/trade-local returns an unsigned transaction and is documented
        # without an API-key query. PUMPPORTAL_API_KEY belongs to /api/trade
        # (Lightning), not this Local endpoint. Strip stale keys inherited
        # from older deployment configuration instead of retrying a bad URL.
        url = _pumpportal_local_url_without_api_key(url)
        return url, False
    # Preserve explicitly configured credentials for non-official compatible
    # gateways; never rewrite a private proxy URL based on PumpPortal semantics.
    configured = any(
        key.lower() in {"api-key", "api_key"} and bool(value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
    )
    return url, configured

def _pumpportal_local_url_without_api_key(url: str) -> str:
    """Return the official Local endpoint without Lightning-style API-key query args."""
    parsed = urlsplit(str(url or ""))
    if (parsed.hostname or "").lower() not in {"pumpportal.fun", "www.pumpportal.fun"}:
        return str(url or "")
    query = [
        (key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if key.lower() not in {"api-key", "api_key"}
    ]
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment))


JUPITER_SWAP_V2_URL = "https://api.jup.ag/swap/v2"
# All /order requests share one organisation-wide Jupiter rate-limit bucket.
# Serialize order acquisition and honor the provider's sliding-window reset
# after HTTP 429 so concurrent position exits do not stampede the same API key.
_JUPITER_ORDER_LOCK = asyncio.Lock()
_JUPITER_ORDER_COOLDOWN_UNTIL = 0.0
_JUPITER_ORDER_NEXT_REQUEST_AT = 0.0
# Keep below Jupiter's documented Free-tier 1 RPS limit unless a future
# account-aware limiter is introduced. This is routing/API pacing, not a trade threshold.
_JUPITER_ORDER_MIN_INTERVAL_SECONDS = 1.05
_JUPITER_ORDER_DEFAULT_COOLDOWN_SECONDS = 1.1


def _jupiter_rate_limit_delay(headers) -> float:
    """Return a bounded wait derived from Jupiter's documented rate-limit headers."""
    delays = []
    retry_after = headers.get("Retry-After") if headers is not None else None
    if retry_after is not None:
        try:
            delays.append(float(retry_after))
        except (TypeError, ValueError):
            pass
    reset = headers.get("x-ratelimit-reset") if headers is not None else None
    if reset is not None:
        try:
            delays.append(float(reset) - time.time() + 0.25)
        except (TypeError, ValueError):
            pass
    positive = [max(0.25, delay) for delay in delays if math.isfinite(delay)]
    delay = max(positive) if positive else _JUPITER_ORDER_DEFAULT_COOLDOWN_SECONDS
    return min(delay, 3600.0)


SHRINE_SOL_API_URL = "https://sol.shrine.trade/api"
SOL_MINT = "So11111111111111111111111111111111111111112"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"

# QuickNode can enforce endpoint-wide RPS, per-minute, and method limits.
# After an HTTP 429, temporarily stop sending it more reads and let the
# configured Helius/public read-only fallback handle reconciliation.
_QUICKNODE_COOLDOWN_UNTIL = 0.0
_QUICKNODE_COOLDOWN_SECONDS = 60.0
# PublicNode's documented Solana HTTP gateway supports read RPC and signed
# transaction relay. Foundation public RPC remains read-only.
_PUBLICNODE_RPC = "https://solana-rpc.publicnode.com"
_PROVIDER_COOLDOWN_UNTIL = {}
# Transport timeouts on one RPC capability must not suppress the other.
# Authentication/quota/HTTP rate limits still apply to the entire provider.
_PROVIDER_TRANSPORT_COOLDOWN_UNTIL = {}
# Throttle emergency read-only probes when normal provider cooldowns exclude every endpoint.
_EXECUTION_READ_EMERGENCY_LAST_ATTEMPT = {}
_EXECUTION_READ_EMERGENCY_LOCK = threading.Lock()


def _rpc_providers(*, broadcast=False, reserve_first=False, explicit_primary=None, execution_read=False, transport_scope=None):
    helius = explicit_primary or os.getenv("HELIUS_RPC_URL", "").strip()
    quicknode = os.getenv("QUICKNODE_RPC_URL", "").strip()
    quicknode_token = os.getenv("QUICKNODE_AUTH_TOKEN", "").strip()
    alchemy = os.getenv("ALCHEMY_SOLANA_RPC_URL", "").strip()
    publicnode = os.getenv("PUBLICNODE_SOLANA_RPC_URL", _PUBLICNODE_RPC).strip()
    if broadcast:
        # Alchemy's Solana endpoint documents standard sendTransaction support.
        # Keep it optional and separate from read-only provider candidates.
        candidates = [
            (helius, {}, "helius"),
            (quicknode if quicknode_token else "", {"x-token": quicknode_token}, "quicknode"),
            (alchemy, {}, "alchemy"),
            (publicnode, {}, "publicnode"),
        ]
    else:
        chainstack = os.getenv("CHAINSTACK_SOLANA_RPC_URL", "").strip()
        alchemy = os.getenv("ALCHEMY_SOLANA_RPC_URL", "").strip()
        solanatracker = os.getenv("SOLANATRACKER_SOLANA_RPC_URL", "").strip()
        onfinality = os.getenv("ONFINALITY_SOLANA_RPC_URL", "").strip()
        # Chainstack, SolanaTracker and OnFinality remain read-only candidates;
        # Alchemy is independently eligible for signed relay above.
        candidates = [(chainstack, {}, "chainstack"), (alchemy, {}, "alchemy"),
                      (solanatracker, {}, "solanatracker"), (onfinality, {}, "onfinality"),
                      (quicknode if quicknode_token else "", {"x-token": quicknode_token}, "quicknode"),
                      (publicnode, {}, "publicnode")]
    if reserve_first:
        if broadcast:
            candidates = [candidates[3], candidates[2], candidates[1], candidates[0]]
        else:
            # Preserve the reserve-first read mode: PublicNode, then QuickNode,
            # followed by the additional paid read-only providers.
            candidates = [candidates[5], candidates[4], candidates[0],
                          candidates[1], candidates[2], candidates[3]]
    if not broadcast:
        # Helius is reserved for wallet/order resolution, never market discovery.
        # A real pending signature must have access to the configured execution RPC.
        if execution_read:
            candidates.append((helius, {}, "helius"))
        candidates.append(("https://api.mainnet-beta.solana.com", {}, "solana_public"))
    result = []
    seen = set()
    now = time.monotonic()
    for url, headers, name in candidates:
        if not url.startswith("https://") or url in seen:
            continue
        if now < _PROVIDER_COOLDOWN_UNTIL.get(name, 0):
            continue
        if now < _PROVIDER_TRANSPORT_COOLDOWN_UNTIL.get((name, transport_scope or ("broadcast" if broadcast else "read")), 0):
            continue
        if name == "quicknode" and now < _QUICKNODE_COOLDOWN_UNTIL:
            continue
        seen.add(url)
        result.append((url, headers, name))
    return result


def _rpc_outage(status, body):
    error = body.get("error") if isinstance(body, dict) else None
    message = str(error.get("message", "")) if isinstance(error, dict) else ""
    msg = message.lower()
    if status in (401, 402, 403, 408, 429) or status >= 500:
        return True
    return bool(isinstance(error, dict) and (
        str(error.get("code")) in {"-32005", "-32429"} or
        any(x in msg for x in ("rate limit", "too many requests", "quota", "out of credits", "credit limit",
                               "credits exhausted", "daily request limit", "monthly request limit"))
    ))


def _cooldown_provider(name, status=None, body=None, retry_after=None, *, scope=None):
    global _QUICKNODE_COOLDOWN_UNTIL
    if status is None and (scope in {"read", "broadcast", "simulation"} or (isinstance(scope, str) and scope.startswith("method:"))):
        now = time.monotonic()
        key = (name, scope)
        previous = _PROVIDER_TRANSPORT_COOLDOWN_UNTIL.get(key, 0)
        _PROVIDER_TRANSPORT_COOLDOWN_UNTIL[key] = max(previous, now + 60.0)
        if previous <= now:
            log.warning("Solana RPC transport cooling down provider=%s scope=%s seconds=60", name, scope)
        return
    err = body.get("error") if isinstance(body, dict) else None
    message = str(err.get("message", "")) if isinstance(err, dict) else ""
    lower = message.lower()
    delay = 60.0 if status is None or status >= 500 else 300.0
    if retry_after is not None:
        try:
            delay = max(delay, min(float(retry_after), 3600.0))
        except (TypeError, ValueError):
            pass
    if "daily request limit" in lower:
        now_epoch = time.time()
        delay = max(delay, ((int(now_epoch) // 86400) + 1) * 86400 - now_epoch)
    elif "quota" in lower or "credits" in lower or "credit limit" in lower or status == 402:
        delay = max(delay, 3600.0)
    now = time.monotonic()
    previous = _PROVIDER_COOLDOWN_UNTIL.get(name, 0)
    _PROVIDER_COOLDOWN_UNTIL[name] = max(previous, now + delay)
    if name == "quicknode":
        _QUICKNODE_COOLDOWN_UNTIL = max(_QUICKNODE_COOLDOWN_UNTIL, now + delay)
    if previous <= now:
        log.warning("Solana RPC cooling down provider=%s http=%s seconds=%.0f", name, status, delay)


def _cooldown_rpc_transport_exception(name, exc, *, scope):
    # TLS verification failures are endpoint-wide, not method-specific.
    # Do not disable certificate verification or retry it on every RPC method.
    if isinstance(exc, (ClientConnectorSSLError, ClientConnectorCertificateError)):
        _cooldown_provider(name)
        log.warning("Solana RPC TLS verification failed; provider temporarily unavailable provider=%s", name)
    else:
        _cooldown_provider(name, scope=scope)


async def _rpc_response_once(session, url, headers, payload, *, deadline):
    async def call():
        kwargs = {"json": payload}
        if headers:
            kwargs["headers"] = headers
        async with session.post(url, **kwargs) as response:
            status = response.status
            retry_after = response.headers.get("Retry-After") if hasattr(response, "headers") else None
            try:
                body = await response.json(content_type=None)
            except Exception:
                body = None
            return status, body, retry_after
    return await asyncio.wait_for(call(), timeout=deadline)


async def probe_read_rpc_providers() -> dict:
    """Probe each eligible read RPC with getVersion; never changes trading failover or broadcasts."""
    providers = _rpc_providers()
    payload = {"jsonrpc": "2.0", "id": 1, "method": "getVersion", "params": []}
    outcomes = {}
    if not providers:
        log.warning("Solana RPC health probe skipped reason=no_eligible_read_providers")
        return outcomes
    timeout = ClientTimeout(total=4, connect=2)
    async with ClientSession(timeout=timeout) as session:
        async def probe_one(url, headers, name):
            started = time.monotonic()
            try:
                status, data, _ = await _rpc_response_once(
                    session, url, headers, payload, deadline=3.0
                )
                elapsed_ms = int((time.monotonic() - started) * 1000)
                error = data.get("error") if isinstance(data, dict) else None
                code = error.get("code") if isinstance(error, dict) else None
                if isinstance(code, (str, int)) and not isinstance(code, bool):
                    code = str(code)[:24]
                else:
                    code = None
                ok = status == 200 and isinstance(data, dict) and not error and isinstance(data.get("result"), dict)
                outcomes[name] = "healthy" if ok else "unavailable"
                log.info(
                    "Solana RPC health probe provider=%s outcome=%s http=%s rpc_code=%s elapsed_ms=%d",
                    name, outcomes[name], status, code, elapsed_ms,
                )
            except Exception as exc:
                elapsed_ms = int((time.monotonic() - started) * 1000)
                reason = "timeout" if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) else "connection_or_client_error"
                outcomes[name] = "unavailable"
                log.warning(
                    "Solana RPC health probe provider=%s outcome=unavailable reason=%s error_type=%s elapsed_ms=%d",
                    name, reason, type(exc).__name__, elapsed_ms,
                )
        await asyncio.gather(*(probe_one(url, headers, name) for url, headers, name in providers))
    return outcomes


async def _send_signed_rpc(session, payload, signature, *, exclude=()):
    """Relay exactly the same signed transaction on provider outage.

    A rejected preflight after an ambiguous relay is NOT proof of failure.
    Never rebuild here; return an inconclusive response for reconciliation.
    """
    if payload.get("method") != "sendTransaction":
        raise LiveExecutionError("invalid_signed_rpc_method")
    transaction = VersionedTransaction.from_bytes(base64.b64decode(payload["params"][0], validate=True))
    if not transaction.signatures or str(transaction.signatures[0]) != signature:
        raise LiveExecutionError("signed_transaction_signature_mismatch")
    ambiguous = False
    last_provider = "none"
    attempted = 0
    # Retry only the identical signed payload. Provider-level diagnostics must
    # never include endpoint URLs, credentials, transaction bytes or signatures.
    for url, headers, name in _rpc_providers(broadcast=True):
        if name in exclude:
            continue
        attempted += 1
        last_provider = name
        started = time.monotonic()
        try:
            status, body, retry_after = await _rpc_response_once(
                session, url, headers, payload, deadline=4.0)
        except Exception as exc:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            reason = "timeout" if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) else "transport_error"
            log.warning(
                "Solana broadcast attempt provider=%s attempt=%d outcome=ambiguous reason=%s error_type=%s elapsed_ms=%d",
                name, attempted, reason, type(exc).__name__, elapsed_ms,
            )
            _cooldown_rpc_transport_exception(name, exc, scope="broadcast")
            ambiguous = True
            continue

        elapsed_ms = int((time.monotonic() - started) * 1000)
        rpc_error = body.get("error") if isinstance(body, dict) else None
        rpc_code = rpc_error.get("code") if isinstance(rpc_error, dict) else None
        if isinstance(rpc_code, (str, int)) and not isinstance(rpc_code, bool):
            rpc_code = str(rpc_code)[:24]
        else:
            rpc_code = None

        if _rpc_outage(status, body):
            log.warning(
                "Solana broadcast attempt provider=%s attempt=%d outcome=provider_unavailable http=%s rpc_code=%s elapsed_ms=%d",
                name, attempted, status, rpc_code, elapsed_ms,
            )
            _cooldown_provider(name, status, body, retry_after)
            ambiguous = True
            continue
        if status == 200 and isinstance(body, dict) and not body.get("error"):
            if body.get("result") == signature:
                log.info(
                    "Solana broadcast attempt provider=%s attempt=%d outcome=accepted http=200 elapsed_ms=%d",
                    name, attempted, elapsed_ms,
                )
                return status, body, name
            # A mismatched signature is unsafe; do not mark terminal success.
            log.error(
                "Solana broadcast attempt provider=%s attempt=%d outcome=signature_mismatch http=200 elapsed_ms=%d",
                name, attempted, elapsed_ms,
            )
            ambiguous = True
            continue
        if not isinstance(body, dict):
            log.warning(
                "Solana broadcast attempt provider=%s attempt=%d outcome=ambiguous reason=invalid_response http=%s elapsed_ms=%d",
                name, attempted, status, elapsed_ms,
            )
            ambiguous = True
            _cooldown_provider(name, status, body, retry_after)
            continue
        log.warning(
            "Solana broadcast attempt provider=%s attempt=%d outcome=rejected http=%s rpc_code=%s ambiguous_before=%s elapsed_ms=%d",
            name, attempted, status, rpc_code, ambiguous, elapsed_ms,
        )
        if ambiguous:
            return 503, None, name
        return status, body, name
    log.warning(
        "Solana broadcast exhausted attempts=%d last_provider=%s outcome=unknown ambiguous=%s",
        attempted, last_provider, ambiguous,
    )
    return 503, None, last_provider


def _simulation_only_bytes(raw: bytes) -> bytes:
    """Preserve the exact message but make execution cryptographically impossible."""
    transaction = VersionedTransaction.from_bytes(raw)
    message = transaction.message
    return bytes(VersionedTransaction.populate(
        message, [Signature.default()] * int(message.header.num_required_signatures)
    ))


async def _simulate_signed_rpc(session, payload, rpc_url):
    """Maintain the mandatory BUY cost check on the best available execution RPC."""
    for url, headers, name in _rpc_providers(broadcast=True, explicit_primary=rpc_url, transport_scope="simulation"):
        try:
            status, body, retry_after = await _rpc_response_once(
                session, url, headers, payload, deadline=1.7)
        except Exception as exc:
            _cooldown_rpc_transport_exception(name, exc, scope="simulation")
            continue
        if _rpc_outage(status, body):
            _cooldown_provider(name, status, body, retry_after)
            continue
        if status == 200 and isinstance(body, dict) and not body.get("error"):
            return body
        # If the provider returns a valid RPC error, do not treat it as a
        # successful simulation. Try a separate execution provider only.
    raise LiveExecutionError("pump_buy_cost_check_unavailable")



class LiveExecutionDisabled(RuntimeError):
    pass


class LiveExecutionError(RuntimeError):
    pass


def live_execution_enabled() -> bool:
    return os.getenv("SNIPER_LIVE_TRADING_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}


def live_buy_enabled() -> bool:
    """New Live buys are opt-in separately; exits remain available when this is off."""
    return os.getenv("SNIPER_LIVE_BUY_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"}


def classify_signature_status(status: Any) -> str | None:
    """Return confirmed/failed only for a definitive chain status."""
    if not isinstance(status, dict) or status.get("confirmationStatus") not in {"confirmed", "finalized"}:
        return None
    return "failed" if status.get("err") is not None else "confirmed"


def _rpc_diagnostic_fields(http_status, data):
    """Return sanitized diagnostic fields; never include endpoint URLs or provider text."""
    rpc_error = data.get("error") if isinstance(data, dict) else None
    rpc_code = rpc_error.get("code") if isinstance(rpc_error, dict) else None
    if isinstance(rpc_code, (str, int)) and not isinstance(rpc_code, bool):
        rpc_code = str(rpc_code)[:24]
    else:
        rpc_code = None
    if http_status != 200:
        reason = "http_status"
    elif data is None:
        reason = "invalid_json"
    elif isinstance(rpc_error, dict):
        reason = "json_rpc_error"
    elif not isinstance(data, dict):
        reason = "invalid_response"
    elif "result" not in data:
        reason = "missing_result"
    else:
        reason = "response_received"
    return reason, rpc_code


async def _solana_rpc_call(method: str, params: list) -> Any:
    """Read through PublicNode first; use Helius credits only when needed.

    Null transaction lookups and empty signature histories remain inconclusive.
    Foundation mainnet is a read-only last resort; broadcasts are separate.
    """
    if method == "sendTransaction":
        raise LiveExecutionError("read_rpc_cannot_broadcast")
    if method == "simulateTransaction":
        if len(params) != 2 or not isinstance(params[1], dict):
            raise LiveExecutionError("simulation_payload_invalid")
        params = [
            base64.b64encode(_simulation_only_bytes(base64.b64decode(params[0], validate=True))).decode("ascii"),
            {**params[1], "sigVerify": False},
        ]
    execution_read = method in {"getSignatureStatuses", "getTransaction", "getSignaturesForAddress", "getTokenAccountsByOwner", "getAccountInfo", "getProgramAccounts", "getMultipleAccounts", "getTokenSupply", "getBalance"}
    provider_candidates = _rpc_providers(reserve_first=True, **({"execution_read": True} if execution_read else {}))
    # Some gateways reject specific indexed read methods (e.g. token account
    # enumeration) while their other methods and sendTransaction remain healthy.
    providers = [
        item for item in provider_candidates
        if time.monotonic() >= _PROVIDER_TRANSPORT_COOLDOWN_UNTIL.get((item[2], "method:" + method), 0)
    ]
    if not providers and execution_read and provider_candidates:
        # Bypass only this method-specific transport cooldown, and only for
        # providers that passed the normal provider-wide/read cooldown filters.
        # Never probe providers cooling down for auth, quota, HTTP 429 or credits.
        now_mono = time.monotonic()
        with _EXECUTION_READ_EMERGENCY_LOCK:
            last_attempt = _EXECUTION_READ_EMERGENCY_LAST_ATTEMPT.get(method, 0.0)
            if now_mono - last_attempt >= 2.0:
                _EXECUTION_READ_EMERGENCY_LAST_ATTEMPT[method] = now_mono
                providers = provider_candidates
                log.warning(
                    "Solana RPC execution-read method-cooldown fallback method=%s providers=%s",
                    method, ",".join(item[2] for item in providers),
                )
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    timeout = ClientTimeout(total=8, connect=3)
    last_result = None
    successful_response = False
    attempted = 0
    inconclusive_empty_responses = 0
    inconclusive_empty_providers = []
    if not providers:
        log.warning("Solana RPC failover exhausted method=%s attempted=0 reason=no_eligible_providers", method)
    async with ClientSession(timeout=timeout) as session:
        for rpc_url, headers, provider_name in providers:
            if time.monotonic() < _PROVIDER_COOLDOWN_UNTIL.get(provider_name, 0):
                continue
            attempted += 1
            started = time.monotonic()
            try:
                http_status, data, retry_after = await _rpc_response_once(
                    session, rpc_url, headers, payload, deadline=3.0)
                elapsed_ms = int((time.monotonic() - started) * 1000)
                rpc_error = data.get("error") if isinstance(data, dict) else None
                # A structured method/parameter restriction is not an account
                # authentication failure. In particular, production returned
                # HTTP 403 + JSON-RPC -32602 for getTokenAccountsByOwner.
                # Never downgrade 401/429, explicit account/auth or quota errors.
                err_text = str(rpc_error.get("message") or "").lower() if isinstance(rpc_error, dict) else ""
                if (
                    http_status == 403 and isinstance(rpc_error, dict)
                    and str(rpc_error.get("code")) in {"-32601", "-32602"}
                    and not any(marker in err_text for marker in (
                        "api key", "unauthorized", "authentication", "quota", "credit",
                        "rate limit", "subscription", "account suspended", "access token",
                    ))
                ):
                    key = (provider_name, "method:" + method)
                    _PROVIDER_TRANSPORT_COOLDOWN_UNTIL[key] = max(
                        _PROVIDER_TRANSPORT_COOLDOWN_UNTIL.get(key, 0), time.monotonic() + 300.0
                    )
                    log.warning(
                        "Solana RPC method restricted provider=%s method=%s http=403 rpc_code=%s cooldown_s=300",
                        provider_name, method, str(rpc_error["code"]),
                    )
                    continue
                if _rpc_outage(http_status, data):
                    reason, rpc_code = _rpc_diagnostic_fields(http_status, data)
                    log.warning(
                        "Solana RPC attempt provider=%s method=%s outcome=provider_outage reason=%s http=%s rpc_code=%s elapsed_ms=%d",
                        provider_name, method, reason, http_status, rpc_code, elapsed_ms,
                    )
                    _cooldown_provider(provider_name, http_status, data, retry_after)
                    continue
                if http_status != 200 or not isinstance(data, dict) or data.get("error") or "result" not in data:
                    reason, rpc_code = _rpc_diagnostic_fields(http_status, data)
                    log.warning(
                        "Solana RPC attempt provider=%s method=%s outcome=rejected reason=%s http=%s rpc_code=%s elapsed_ms=%d",
                        provider_name, method, reason, http_status, rpc_code, elapsed_ms,
                    )
                    continue
                result = data.get("result")
                if method == "getSignatureStatuses" and (
                    not isinstance(result, dict)
                    or not isinstance(result.get("value"), list)
                    or len(result["value"]) != len(params[0])
                    or any(item is not None and not isinstance(item, dict) for item in result["value"])
                ):
                    log.warning("Solana RPC malformed signature status provider=%s", provider_name)
                    continue
                if method == "getTransaction" and result is not None and (
                    not isinstance(result, dict) or not isinstance(result.get("meta"), dict)
                    or "err" not in result["meta"]
                ):
                    log.warning("Solana RPC malformed transaction response provider=%s", provider_name)
                    continue
                successful_response = True
                last_result = result
                empty_history = (
                    method == "getSignatureStatuses"
                    and isinstance(last_result, dict)
                    and isinstance(last_result.get("value"), list)
                    and all(item is None for item in last_result["value"])
                )
                if last_result is None or empty_history or (method == "getSignaturesForAddress" and last_result == []):
                    inconclusive_empty_responses += 1
                    inconclusive_empty_providers.append(provider_name)
                    log.info(
                        "Solana RPC attempt provider=%s method=%s outcome=empty_inconclusive elapsed_ms=%d",
                        provider_name, method, elapsed_ms,
                    )
                    continue
                log.info(
                    "Solana RPC attempt provider=%s method=%s outcome=success elapsed_ms=%d",
                    provider_name, method, elapsed_ms,
                )
                return last_result
            except Exception as exc:
                elapsed_ms = int((time.monotonic() - started) * 1000)
                error_type = type(exc).__name__
                reason = "timeout" if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) else "connection_or_client_error"
                log.warning(
                    "Solana RPC attempt provider=%s method=%s outcome=exception reason=%s error_type=%s elapsed_ms=%d",
                    provider_name, method, reason, error_type, elapsed_ms,
                )
                _cooldown_rpc_transport_exception(provider_name, exc, scope="method:" + method)
    log.warning(
        "Solana RPC failover exhausted method=%s attempted=%d successful_response=%s",
        method, attempted, successful_response,
    )
    # A single provider returning null/empty cannot establish transaction absence:
    # another provider may be lagging, pruned, or unavailable. Require two
    # independent providers to agree before callers may treat absence as evidence.
    if method in {"getSignatureStatuses", "getTransaction"} and inconclusive_empty_responses < 2:
        log.warning(
            "Solana RPC absence quorum not met method=%s empty_responses=%d providers=%s",
            method, inconclusive_empty_responses, ",".join(inconclusive_empty_providers) or "none",
        )
        raise LiveExecutionError("solana_rpc_absence_quorum_not_met")
    if successful_response:
        return last_result
    raise LiveExecutionError("solana_rpc_request_inconclusive")


async def fetch_signature_status(signature: str) -> dict | None:
    if not isinstance(signature, str) or not re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{80,100}", signature):
        return None
    result = await _solana_rpc_call("getSignatureStatuses", [[signature], {"searchTransactionHistory": True}])
    values = result.get("value") if isinstance(result, dict) else None
    if not isinstance(values, list) or not values or not isinstance(values[0], dict):
        return None
    return values[0]

async def check_execution_rpc() -> bool:
    """Check execution RPC with independent read methods before allowing manual SELL.

    Some providers restrict or cool down getSlot while remaining healthy for
    account reads used by the actual SELL path. Do not equate one method's
    failure with total RPC outage: fall back to a read-only sysvar account
    request. This never signs, broadcasts, or changes trading state.
    """
    try:
        slot = await _solana_rpc_call("getSlot", [{"commitment": "confirmed"}])
        if isinstance(slot, int) and not isinstance(slot, bool) and slot > 0:
            return True
    except Exception as exc:
        log.warning("Live execution RPC getSlot probe failed (%s); trying account-read fallback", type(exc).__name__)
    try:
        result = await _solana_rpc_call(
            "getMultipleAccounts",
            [["SysvarRent111111111111111111111111111111111"],
             {"encoding": "base64", "commitment": "confirmed"}],
        )
        values = result.get("value") if isinstance(result, dict) else None
        healthy = (
            isinstance(values, list) and len(values) == 1
            and isinstance(values[0], dict)
            and values[0].get("owner") == "Sysvar1111111111111111111111111111111111111"
        )
        if healthy:
            log.info("Live execution RPC preflight passed via getMultipleAccounts fallback")
            return True
        log.warning("Live execution RPC account-read fallback returned an invalid response")
    except Exception as exc:
        log.warning("Live execution RPC account-read fallback failed (%s)", type(exc).__name__)
    return False


async def get_wallet_sol_balance_lamports(public_key: str) -> int:
    if not MINT_RE.fullmatch(str(public_key or "")):
        raise ValueError("invalid_wallet_public_key")
    result = await _solana_rpc_call("getBalance", [public_key, {"commitment": "confirmed"}])
    value = result.get("value") if isinstance(result, dict) else None
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise LiveExecutionError("solana_balance_response_invalid")
    return value


async def _get_wallet_token_balance_via_program_accounts(public_key: str, mint: str) -> dict:
    """Exact owner+mint balance fallback when RPC providers restrict getTokenAccountsByOwner.

    This queries only the selected mint and wallet-owner memcmp filters on the
    mint's token program. It is not a wallet-wide scan and returns a total only
    after every returned account has passed binary owner/mint/program checks.
    """
    # Fetch the mint first to select exactly one token program.
    mint_account = await _solana_rpc_call(
        "getAccountInfo",
        [mint, {"encoding": "jsonParsed", "commitment": "confirmed"}],
    )
    mint_account = mint_account.get("value") if isinstance(mint_account, dict) else None
    programs = (SPL_TOKEN_PROGRAM_ID, TOKEN_2022_PROGRAM_ID)
    if not isinstance(mint_account, dict) or mint_account.get("owner") not in programs:
        raise LiveExecutionError("solana_token_mint_program_unverified")
    parsed_mint = mint_account.get("data", {}).get("parsed", {}) if isinstance(mint_account.get("data"), dict) else {}
    mint_info = parsed_mint.get("info", {}) if isinstance(parsed_mint, dict) else {}
    decimals = mint_info.get("decimals") if isinstance(mint_info, dict) else None
    if (not isinstance(parsed_mint, dict) or parsed_mint.get("type") != "mint"
            or not isinstance(decimals, int) or isinstance(decimals, bool)
            or not 0 <= decimals <= 18):
        raise LiveExecutionError("solana_token_mint_decimals_unverified")
    program = mint_account["owner"]
    accounts_result = await _solana_rpc_call(
        "getProgramAccounts",
        [
            program,
            {
                "encoding": "base64",
                "commitment": "confirmed",
                "filters": [
                    {"memcmp": {"offset": 0, "bytes": mint}},
                    {"memcmp": {"offset": 32, "bytes": public_key}},
                ],
                "dataSlice": {"offset": 0, "length": 109},
            },
        ],
    )
    if not isinstance(accounts_result, list):
        raise LiveExecutionError("solana_token_program_accounts_response_invalid")
    owner_bytes = bytes(Pubkey.from_string(public_key))
    mint_bytes = bytes(Pubkey.from_string(mint))
    total_raw = 0
    for item in accounts_result:
        account = item.get("account") if isinstance(item, dict) else None
        data = account.get("data") if isinstance(account, dict) else None
        if (not isinstance(account, dict) or account.get("owner") != program
                or not isinstance(data, list) or len(data) < 2
                or data[1] != "base64" or not isinstance(data[0], str)):
            raise LiveExecutionError("solana_token_program_account_invalid")
        try:
            raw = base64.b64decode(data[0], validate=True)
        except Exception as exc:
            raise LiveExecutionError("solana_token_program_account_data_invalid") from exc
        if len(raw) < 109 or raw[:32] != mint_bytes or raw[32:64] != owner_bytes:
            raise LiveExecutionError("solana_token_program_account_identity_mismatch")
        if raw[108] not in {1, 2}:
            raise LiveExecutionError("solana_token_program_account_state_invalid")
        total_raw += int.from_bytes(raw[64:72], "little", signed=False)
    log.warning(
        "Solana token balance used exact filtered getProgramAccounts fallback mint=%s accounts=%s",
        mint, len(accounts_result),
    )
    return {
        "amount": str(Decimal(total_raw).scaleb(-decimals)),
        "rawAmount": str(total_raw),
        "decimals": decimals,
        "balanceScope": "program_accounts_exact",
    }


async def get_wallet_token_balance(public_key: str, mint: str) -> dict:
    """Return parsed wallet token balance for SPL Token and Token-2022 mints."""
    if not MINT_RE.fullmatch(str(public_key or "")) or not MINT_RE.fullmatch(str(mint or "")):
        raise ValueError("invalid_wallet_or_mint")
    try:
        result = await _solana_rpc_call(
            "getTokenAccountsByOwner",
            [public_key, {"mint": mint}, {"encoding": "jsonParsed", "commitment": "confirmed"}],
        )
    except LiveExecutionError as exc:
        if str(exc) != "solana_rpc_request_inconclusive":
            raise
        log.warning(
            "Solana getTokenAccountsByOwner unavailable; using exact mint+owner program-account fallback mint=%s",
            mint,
        )
        return await _get_wallet_token_balance_via_program_accounts(public_key, mint)
    values = result.get("value") if isinstance(result, dict) else None
    if not isinstance(values, list):
        raise LiveExecutionError("solana_token_balance_response_invalid")
    total_raw = 0
    decimals_seen = set()
    for account in values:
        try:
            info = account["account"]["data"]["parsed"]["info"]
            token_amount = info["tokenAmount"]
            if info.get("owner") != public_key or info.get("mint") != mint:
                raise ValueError("token_account_owner_or_mint_mismatch")
            decimals = token_amount["decimals"]
            if (not isinstance(decimals, int) or isinstance(decimals, bool)
                    or not 0 <= decimals <= 18):
                raise ValueError("invalid_token_decimals")
            raw_text = token_amount["amount"]
            if not isinstance(raw_text, str) or not re.fullmatch(r"[0-9]+", raw_text):
                raise ValueError("invalid_raw_token_amount")
            raw_amount = int(raw_text)
            total_raw += raw_amount
            decimals_seen.add(decimals)
        except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
            raise LiveExecutionError("solana_token_balance_parse_failed") from exc
    if len(decimals_seen) > 1:
        raise LiveExecutionError("solana_token_decimals_mismatch")
    decimals = next(iter(decimals_seen), 0)
    # Use exact integer base units. uiAmount/uiAmountString may be rounded or
    # absent for large balances and must never gate a live SELL.
    total = Decimal(total_raw).scaleb(-decimals)
    return {"amount": str(total), "rawAmount": str(total_raw), "decimals": decimals}




async def get_positive_canonical_sell_balance(public_key: str, mint: str) -> dict:
    """Prove a sellable positive lower bound, never a whole-wallet balance.

    Non-indexed account reads are useful when RPC owner enumeration is blocked.
    A missing/empty ATA cannot prove zero holdings, and this function must never
    be used to reconcile, park, burn, close, or account for wallet inventory.
    """
    if not MINT_RE.fullmatch(str(public_key or "")) or not MINT_RE.fullmatch(str(mint or "")):
        raise ValueError("invalid_wallet_or_mint")
    owner = Pubkey.from_string(public_key)
    mint_key = Pubkey.from_string(mint)
    associated_program = Pubkey.from_string("ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL")
    programs = (SPL_TOKEN_PROGRAM_ID, TOKEN_2022_PROGRAM_ID)
    addresses = [
        str(Pubkey.find_program_address(
            [bytes(owner), bytes(Pubkey.from_string(program)), bytes(mint_key)],
            associated_program,
        )[0]) for program in programs
    ]
    # Read the mint too: the account must match the actual token program.
    result = await _solana_rpc_call(
        "getMultipleAccounts",
        [[mint, *addresses], {"encoding": "jsonParsed", "commitment": "confirmed"}],
    )
    values = result.get("value") if isinstance(result, dict) else None
    if not isinstance(values, list) or len(values) != 3:
        raise LiveExecutionError("canonical_sell_balance_unverified")
    mint_value = values[0]
    if (not isinstance(mint_value, dict) or mint_value.get("owner") not in programs
            or mint_value.get("executable") is not False):
        raise LiveExecutionError("canonical_sell_balance_unverified")
    program = mint_value["owner"]
    value = values[1 + programs.index(program)]
    try:
        if not isinstance(value, dict) or value.get("owner") != program or value.get("executable") is not False:
            raise ValueError("invalid_account_program")
        mint_parsed = mint_value["data"]["parsed"]
        parsed = value["data"]["parsed"]
        info = parsed["info"]
        token_amount = info["tokenAmount"]
        decimals = token_amount["decimals"]
        raw_text = token_amount["amount"]
        if (mint_parsed.get("type") != "mint" or parsed.get("type") != "account"
                or info.get("owner") != public_key or info.get("mint") != mint
                or info.get("state") != "initialized"
                or not isinstance(decimals, int) or isinstance(decimals, bool)
                or not 0 <= decimals <= 18
                or mint_parsed["info"]["decimals"] != decimals
                or not isinstance(raw_text, str) or not re.fullmatch(r"[0-9]{1,20}", raw_text)):
            raise ValueError("invalid_account_data")
        raw = int(raw_text)
        if not 0 < raw <= 2**64 - 1:
            raise ValueError("no_positive_balance")
    except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
        raise LiveExecutionError("canonical_sell_balance_unverified") from exc
    log.info("Live SELL positive canonical account verified (lower bound only)")
    return {"amount": str(Decimal(raw).scaleb(-decimals)), "rawAmount": str(raw),
            "decimals": decimals, "balanceScope": "canonical_positive_lower_bound"}


async def fetch_wallet_signatures_since_with_status(public_key: str, since_timestamp: int, *, max_pages: int = 5) -> dict:
    """Return recent wallet signatures and whether history was scanned through the time boundary."""
    if not MINT_RE.fullmatch(str(public_key or "")):
        raise ValueError("invalid_wallet_public_key")
    if not isinstance(since_timestamp, int) or isinstance(since_timestamp, bool) or since_timestamp <= 0:
        raise ValueError("invalid_recovery_timestamp")
    pages = max(1, min(int(max_pages), 10))
    before = None
    found: list[dict] = []
    complete = False
    for _ in range(pages):
        config = {"limit": 1000, "commitment": "confirmed"}
        if before:
            config["before"] = before
        result = await _solana_rpc_call("getSignaturesForAddress", [public_key, config])
        if not isinstance(result, list):
            raise LiveExecutionError("wallet_signature_history_unavailable")
        if not result:
            complete = True
            break
        reached_boundary = False
        page_timestamps_complete = all(
            isinstance(item, dict)
            and isinstance(item.get("blockTime"), int)
            and not isinstance(item.get("blockTime"), bool)
            for item in result
        )
        for item in result:
            if not isinstance(item, dict):
                continue
            block_time = item.get("blockTime")
            signature = item.get("signature")
            # A missing timestamp makes the scan inconclusive: do not claim
            # completeness and never release an order based on this page.
            if not isinstance(block_time, int) or isinstance(block_time, bool):
                continue
            if block_time < since_timestamp:
                reached_boundary = True
                continue
            if isinstance(signature, str) and re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{80,100}", signature):
                found.append({"signature": signature, "slot": item.get("slot"), "blockTime": block_time, "err": item.get("err")})
        if reached_boundary:
            complete = page_timestamps_complete
            break
        if len(result) < 1000:
            complete = page_timestamps_complete
            break
        last = result[-1] if result else None
        before = last.get("signature") if isinstance(last, dict) else None
        if not before:
            complete = True
            break
    return {"signatures": found, "complete": complete}


async def fetch_wallet_signatures_since(public_key: str, since_timestamp: int, *, max_pages: int = 5) -> list[dict]:
    """Compatibility wrapper returning only signatures; empty history is not proof by itself."""
    result = await fetch_wallet_signatures_since_with_status(
        public_key, since_timestamp, max_pages=max_pages
    )
    return result["signatures"]

async def fetch_confirmed_transaction(signature: str, attempts: int = 3, *, require_definitive_absence: bool = False) -> dict | None:
    if not isinstance(signature, str) or not re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{80,100}", signature):
        return None
    attempts = max(1, min(int(attempts), 6))
    absence_verified = False
    for attempt in range(attempts):
        try:
            result = await _solana_rpc_call(
                "getTransaction",
                [signature, {
                    "encoding": "json",
                    "commitment": "confirmed",
                    "maxSupportedTransactionVersion": 1,
                }],
            )
            if isinstance(result, dict) and isinstance(result.get("meta"), dict):
                return result
            if result is None:
                absence_verified = True
        except Exception as exc:
            log.warning("Confirmed transaction lookup inconclusive (%s)", type(exc).__name__)
        if attempt < attempts - 1:
            await asyncio.sleep(0.5)
    if require_definitive_absence and not absence_verified:
        raise LiveExecutionError("transaction_absence_unverified")
    return None


def live_execution_ready() -> bool:
    # Code readiness is separate from the global deployment kill switch.
    # Actual arming also requires database health and SNIPER_LIVE_TRADING_ENABLED.
    rpc_url = os.getenv("HELIUS_RPC_URL", "").strip()
    trade_url = os.getenv("PUMPPORTAL_TRADE_LOCAL_URL", "https://pumpportal.fun/api/trade-local").strip()
    return rpc_url.startswith("https://") and trade_url.startswith("https://") and bool(_rpc_providers(broadcast=True))


def _positive_amount(value: Any, name: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError("invalid_" + name)
    if not math.isfinite(number) or number <= 0:
        raise ValueError("invalid_" + name)
    return number


def build_pumpportal_trade_request(
    *, public_key: str, mint: str, side: str, amount: float,
    max_slippage_bps: int, priority_fee_sol: float, pool: str = "auto",
) -> dict:
    if not MINT_RE.fullmatch(str(mint or "")):
        raise ValueError("invalid_token_mint")
    if side not in {"buy", "sell"}:
        raise ValueError("invalid_trade_side")
    # Keep pool names aligned with the current PumpPortal Local API.
    # "auto" is a documented route selector, not the same as omitting pool
    # (which defaults to "pump"). Preserve that distinction for route probing.
    allowed_pools = {
        "pump", "pump-amm", "raydium", "raydium-cpmm",
        "launchlab", "bonk", "auto",
    }
    if pool not in allowed_pools:
        raise ValueError("invalid_trade_pool")
    if not re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{32,44}", str(public_key or "")):
        raise ValueError("invalid_wallet_public_key")
    amount = _positive_amount(amount, "trade_amount")
    if not isinstance(max_slippage_bps, int) or not 1 <= max_slippage_bps <= 5000:
        raise ValueError("invalid_slippage")
    priority_fee_sol = float(priority_fee_sol)
    if not math.isfinite(priority_fee_sol) or not 0 <= priority_fee_sol <= 0.01:
        raise ValueError("invalid_priority_fee")
    payload = {
        "publicKey": public_key,
        "action": side,
        "mint": mint,
        "amount": amount,
        "denominatedInSol": "true" if side == "buy" else "false",
        "slippage": max_slippage_bps / 100,
        "priorityFee": priority_fee_sol,
    }
    # For SELL route discovery, "auto" is an explicit documented selector;
    # omitting pool means the provider's default "pump" route. Preserve the
    # established BUY payload (no pool field) to avoid changing entry behavior.
    if pool != "auto" or side == "sell":
        payload["pool"] = pool
    return payload


def _append_pump_v2_remaining_account(
    message: MessageV0, mint: str, resolved_account_keys: list[Pubkey] | None = None,
    user: Pubkey | None = None,
) -> MessageV0:
    """Append the Pump v2 and current fee-recipient tail accounts in protocol order.

    SellV3 already has userVolumeAccumulator and buybackFeeRecipient in its
    fixed account list. The post-cashback / fee-recipient upgrades additionally
    require bonding_curve_v2 followed by a writable protocol fee recipient.
    """

    if not isinstance(message, MessageV0):
        raise LiveExecutionError("pump_v2_requires_versioned_transaction")
    static_keys = list(message.account_keys)
    if resolved_account_keys is None:
        if message.address_table_lookups:
            raise LiveExecutionError("pump_v2_lookup_resolution_required")
        resolved_account_keys = list(static_keys)
    if len(resolved_account_keys) < len(static_keys) or resolved_account_keys[:len(static_keys)] != static_keys:
        raise LiveExecutionError("pump_v2_resolved_account_keys_invalid")
    if user is None:
        raise LiveExecutionError("pump_v2_user_key_required")

    key_strings = [str(key) for key in resolved_account_keys]
    pump_program = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
    pumpswap_program = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"
    router_program = "FAdo9NCw1ssek6Z6yeWzWjhLVsr8uiCwcWNUnKgzTnHe"
    has_pump = pump_program in key_strings
    has_pumpswap = pumpswap_program in key_strings
    if has_pump and has_pumpswap:
        raise LiveExecutionError("pump_v2_venue_ambiguous")
    if not has_pump and not has_pumpswap:
        return message

    if has_pumpswap:
        pool_v2, _ = Pubkey.find_program_address(
            [b"pool-v2", bytes(Pubkey.from_string(mint))], Pubkey.from_string(pumpswap_program)
        )
        required_accounts = [(pool_v2, False)]
        fixed_accounts: list[tuple[Pubkey, bool]] = []
    else:
        user_volume_accumulator, _ = Pubkey.find_program_address(
            [b"user_volume_accumulator", bytes(user)], Pubkey.from_string(pump_program)
        )
        bonding_curve_v2, _ = Pubkey.find_program_address(
            [b"bonding-curve-v2", bytes(Pubkey.from_string(mint))], Pubkey.from_string(pump_program)
        )
        # SellV3's IDL declares userVolumeAccumulator as a fixed writable
        # account. It must already be present in PumpPortal's route account set.
        protocol_fee_recipient = Pubkey.from_string(
            "2aSWZ3QXsNLVVBr1UB1HxSw7sqMRR2pv2qa5ohsTi5Gp"
        )
        fixed_accounts = [(user_volume_accumulator, True)]
        # Pump's current breaking-fee-recipient notice requires this mutable
        # protocol recipient AFTER bonding_curve_v2 in both buy and sell tails.
        required_accounts = [(bonding_curve_v2, False), (protocol_fee_recipient, True)]

    loaded_writable_count = sum(len(bytes(lookup.writable_indexes)) for lookup in message.address_table_lookups)
    static_writable_end = len(static_keys) - int(message.header.num_readonly_unsigned_accounts)
    for pubkey, writable in fixed_accounts + required_accounts:
        value = str(pubkey)
        if value not in key_strings:
            if (pubkey, writable) in fixed_accounts:
                raise LiveExecutionError("pump_v2_user_volume_accumulator_missing")
            continue
        index = key_strings.index(value)
        if writable:
            if index < len(static_keys):
                is_writable = index < static_writable_end
            else:
                is_writable = index < len(static_keys) + loaded_writable_count
            if not is_writable:
                raise LiveExecutionError("pump_v2_required_account_readonly")

    missing_writable = [key for key, writable in required_accounts if writable and str(key) not in key_strings]
    missing_readonly = [key for key, writable in required_accounts if not writable and str(key) not in key_strings]
    insert_writable_at = static_writable_end
    new_static_keys = (
        static_keys[:insert_writable_at]
        + missing_writable
        + static_keys[insert_writable_at:]
        + missing_readonly
    )
    writable_shift = len(missing_writable)
    readonly_shift = len(missing_readonly)
    new_header = MessageHeader(
        message.header.num_required_signatures,
        message.header.num_readonly_signed_accounts,
        message.header.num_readonly_unsigned_accounts + readonly_shift,
    )

    def remap_index(index: int) -> int:
        if index < insert_writable_at:
            return index
        if index < len(static_keys):
            return index + writable_shift
        return index + writable_shift + readonly_shift

    new_resolved_keys = new_static_keys + list(resolved_account_keys[len(static_keys):])
    if len(new_resolved_keys) > 256:
        raise LiveExecutionError("pump_v2_account_index_limit")
    instructions = []
    router_indexes = []
    direct_indexes = []
    for instruction in message.instructions:
        program_index = remap_index(int(instruction.program_id_index))
        account_indexes = [remap_index(int(index)) for index in bytes(instruction.accounts)]
        if program_index < len(new_resolved_keys):
            program_id = str(new_resolved_keys[program_index])
            if program_id == router_program:
                router_indexes.append(len(instructions))
            elif program_id in {pump_program, pumpswap_program}:
                direct_indexes.append(len(instructions))
        instructions.append(CompiledInstruction(program_index, bytes(instruction.data), bytes(account_indexes)))

    if router_indexes:
        target_index = router_indexes[0]
    elif direct_indexes:
        target_index = direct_indexes[0]
    else:
        raise LiveExecutionError("pump_v2_venue_instruction_missing")

    target = instructions[target_index]
    target_accounts = list(bytes(target.accounts))
    if fixed_accounts:
        fixed_index = new_resolved_keys.index(fixed_accounts[0][0])
        if fixed_index not in target_accounts:
            raise LiveExecutionError("pump_v2_user_volume_accumulator_not_in_route")
    desired_indexes = [new_resolved_keys.index(key) for key, _writable in required_accounts]
    # Preserve the route's fixed account layout; append only the v2 tail PDA.
    if target_accounts[-len(desired_indexes):] != desired_indexes:
        target_accounts.extend(desired_indexes)
    instructions[target_index] = CompiledInstruction(
        int(target.program_id_index), bytes(target.data), bytes(target_accounts)
    )
    return MessageV0(
        new_header, new_static_keys, message.recent_blockhash,
        instructions, list(message.address_table_lookups),
    )

async def _prepare_local_trade_order_v2_accounts(
    order: dict, *, mint: str, public_key: str, provider: str,
) -> dict:
    """Normalize Pump/PumpSwap cashback remaining accounts before simulation/signing."""
    if not isinstance(order, dict) or not isinstance(order.get("tx"), str):
        raise LiveExecutionError(provider + "_order_transaction_unavailable")
    try:
        raw = base64.b64decode(order["tx"], validate=True)
        unsigned = VersionedTransaction.from_bytes(raw)
        message = unsigned.message
        if not isinstance(message, MessageV0):
            raise LiveExecutionError(provider + "_requires_v0_transaction")
        resolved = await _resolve_message_v0_account_keys(message)
        updated = _append_pump_v2_remaining_account(
            message, mint, resolved, user=Pubkey.from_string(public_key)
        )
        pump_program = Pubkey.from_string("6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P")
        user_volume_accumulator, _ = Pubkey.find_program_address(
            [b"user_volume_accumulator", bytes(Pubkey.from_string(public_key))], pump_program
        )
        bonding_curve_v2, _ = Pubkey.find_program_address(
            [b"bonding-curve-v2", bytes(Pubkey.from_string(mint))], pump_program
        )
        protocol_fee_recipient = Pubkey.from_string(
            "2aSWZ3QXsNLVVBr1UB1HxSw7sqMRR2pv2qa5ohsTi5Gp"
        )
        updated_resolved = list(updated.account_keys) + list(resolved[len(message.account_keys):])
        for instruction in updated.instructions:
            program_index = int(instruction.program_id_index)
            if program_index >= len(updated_resolved) or updated_resolved[program_index] != pump_program:
                continue
            account_indexes = list(bytes(instruction.accounts))
            account_keys = [
                str(updated_resolved[index]) if index < len(updated_resolved) else "out_of_range"
                for index in account_indexes
            ]
            instruction_data = bytes(instruction.data)
            sell_amount_raw = int.from_bytes(instruction_data[8:16], "little") if len(instruction_data) >= 24 else None
            min_sol_output_lamports = int.from_bytes(instruction_data[16:24], "little") if len(instruction_data) >= 24 else None
            tail_start = max(0, len(account_keys) - 12)
            log.info(
                "%s Pump SellV3 account diagnostic mint=%s discriminator=%s data_len=%s amount_raw=%s min_sol_output_lamports=%s account_count=%s uva_positions=%s curve_v2_positions=%s tail=%s",
                provider, mint, instruction_data[:8].hex(), len(instruction_data),
                sell_amount_raw, min_sol_output_lamports, len(account_keys),
                [i for i, key in enumerate(account_keys) if key == str(user_volume_accumulator)],
                [i for i, key in enumerate(account_keys) if key == str(bonding_curve_v2)],
                [f"{i}:{key}" for i, key in enumerate(account_keys[tail_start:], start=tail_start)],
            )
        if bytes(updated) == bytes(message):
            return order
        if any(signature != Signature.default() for signature in unsigned.signatures):
            raise LiveExecutionError(provider + "_cannot_rewrite_partially_signed_transaction")
        normalized = VersionedTransaction.populate(
            updated, [Signature.default() for _ in range(updated.header.num_required_signatures)]
        )
        result = dict(order)
        result["tx"] = base64.b64encode(bytes(normalized)).decode("ascii")
        log.info(
            "%s trade account tail normalized mint=%s original_accounts=%s normalized_accounts=%s",
            provider, mint,
            sum(len(bytes(ix.accounts)) for ix in message.instructions),
            sum(len(bytes(ix.accounts)) for ix in updated.instructions),
        )
        return result
    except LiveExecutionError:
        raise
    except Exception as exc:
        raise LiveExecutionError(provider + "_v2_account_normalization_failed") from exc


def _expand_message_v0_account_keys(message: MessageV0, lookup_addresses: dict[str, list[Pubkey]]) -> list[Pubkey]:
    """Resolve compiled account indexes using Solana v0 loaded-address ordering."""
    writable_loaded: list[Pubkey] = []
    readonly_loaded: list[Pubkey] = []
    for lookup in message.address_table_lookups:
        table_key = str(lookup.account_key)
        addresses = lookup_addresses.get(table_key)
        if addresses is None:
            raise LiveExecutionError("address_lookup_table_unavailable")
        for index in bytes(lookup.writable_indexes):
            if index >= len(addresses):
                raise LiveExecutionError("address_lookup_table_index_out_of_range")
            writable_loaded.append(addresses[index])
        for index in bytes(lookup.readonly_indexes):
            if index >= len(addresses):
                raise LiveExecutionError("address_lookup_table_index_out_of_range")
            readonly_loaded.append(addresses[index])
    return list(message.account_keys) + writable_loaded + readonly_loaded


async def _resolve_message_v0_account_keys(message: MessageV0) -> list[Pubkey]:
    """Resolve every ALT used by a v0 message through read-only Solana RPC."""
    lookup_addresses: dict[str, list[Pubkey]] = {}
    for lookup in message.address_table_lookups:
        table_key = str(lookup.account_key)
        result = await _solana_rpc_call(
            "getAccountInfo",
            [table_key, {"encoding": "base64", "commitment": "confirmed"}],
        )
        value = result.get("value") if isinstance(result, dict) else None
        if not isinstance(value, dict) or value.get("owner") != str(ADDRESS_LOOKUP_TABLE_PROGRAM_ID):
            raise LiveExecutionError("address_lookup_table_account_invalid")
        data = value.get("data")
        if not isinstance(data, list) or len(data) < 2 or data[1] != "base64" or not isinstance(data[0], str):
            raise LiveExecutionError("address_lookup_table_data_invalid")
        try:
            raw = base64.b64decode(data[0], validate=True)
            table = AddressLookupTable.deserialize(raw)
            lookup_addresses[table_key] = list(table.addresses)
        except Exception as exc:
            raise LiveExecutionError("address_lookup_table_decode_failed") from exc
    return _expand_message_v0_account_keys(message, lookup_addresses)


async def _pumpportal_post_unsigned(session, trade_url: str, *, json_payload=None, form_payload=None):
    """Fetch an unsigned transaction payload; retry only transient provider failures once."""
    headers = (
        {"Content-Type": "application/x-www-form-urlencoded"}
        if form_payload is not None else {"Content-Type": "application/json"}
    )
    kwargs = {"data": form_payload} if form_payload is not None else {"json": json_payload}
    for attempt in range(2):
        try:
            async with session.post(trade_url, **kwargs, headers=headers) as response:
                raw = await response.read()
                status = response.status
                content_type = response.content_type
                retry_after = response.headers.get("Retry-After")
                if status == 400:
                    request_meta = json_payload if isinstance(json_payload, dict) else form_payload or {}
                    request_id = (
                        response.headers.get("x-request-id")
                        or response.headers.get("cf-ray")
                        or response.headers.get("x-correlation-id")
                        or "unavailable"
                    )
                    request_id = re.sub(r"[^A-Za-z0-9_.:-]+", "_", str(request_id))[:80]
                    log.warning(
                        "PumpPortal HTTP 400 build diagnostics side=%s mint=%s pool=%s "
                        "amount=%s denominated_in_sol=%s slippage_pct=%s priority_fee_sol=%s "
                        "content_type=%s response_bytes=%s provider_request_id=%s",
                        str(request_meta.get("action") or "")[:8],
                        str(request_meta.get("mint") or "")[:48],
                        str(request_meta.get("pool") or "default")[:24],
                        str(request_meta.get("amount") or "")[:32],
                        str(request_meta.get("denominatedInSol") or "")[:8],
                        str(request_meta.get("slippage") or "")[:16],
                        str(request_meta.get("priorityFee") or "")[:16],
                        str(content_type or "")[:64], len(raw), request_id,
                    )
        except (asyncio.TimeoutError, OSError, ClientError) as exc:
            if attempt == 0:
                log.warning("PumpPortal unsigned build transport error; retrying once error_type=%s", type(exc).__name__)
                await asyncio.sleep(0.15)
                continue
            raise LiveExecutionError("pumpportal_transport_error") from exc
        if status not in {429, 500, 502, 503, 504} or attempt == 1:
            return raw, status, content_type
        try:
            delay = min(max(float(retry_after or 0.15), 0.05), 0.5)
        except (TypeError, ValueError):
            delay = 0.15
        log.warning("PumpPortal transient HTTP response; retrying unsigned build once http=%s delay_ms=%s", status, int(delay * 1000))
        await asyncio.sleep(delay)
    raise LiveExecutionError("pumpportal_transport_error")


async def _build_pumpportal_message(session, trade_request: dict, user_pubkey: Pubkey):
    """Fetch and safely amend an unsigned PumpPortal message; never signs or broadcasts."""
    trade_url, api_key_configured = _pumpportal_trade_local_url()
    if not trade_url.startswith("https://"):
        raise LiveExecutionError("pumpportal_trade_local_url_invalid")
    raw, status, content_type = await _pumpportal_post_unsigned(
        session, trade_url, json_payload=trade_request,
    )
    # PumpPortal's official Python example submits form-encoded data, while its
    # JavaScript example submits JSON. Some upstream edges accept only one parser
    # path and answer a generic 400 for the other. A build request is unsigned
    # and has no on-chain side effect, so retry this exact request as form data.
    if status == 400:
        raw, status, content_type = await _pumpportal_post_unsigned(
            session, trade_url, form_payload=trade_request,
        )
    # The official Local API documentation specifies /api/trade-local without
    # an API-key query parameter. API keys are documented for the Lightning API.
    # Older deployments may have appended PUMPPORTAL_API_KEY to the Local URL;
    # if that URL is rejected, retry the same unsigned build without that
    # Lightning-style parameter before declaring the provider unavailable.
    keyless_trade_url = _pumpportal_local_url_without_api_key(trade_url)
    if status == 400 and keyless_trade_url != trade_url:
        raw, status, content_type = await _pumpportal_post_unsigned(
            session, keyless_trade_url, json_payload=trade_request,
        )
        if status == 400:
            raw, status, content_type = await _pumpportal_post_unsigned(
                session, keyless_trade_url, form_payload=trade_request,
            )
        if status == 200:
            api_key_configured = False
            log.info("PumpPortal Local unsigned build succeeded without Lightning API-key query parameter")
    # BUY requests omit pool and use PumpPortal's documented default.
    # Only SELL may need an explicit Raydium route after the default route fails.
    # Never probe undocumented pool names or send "auto" as a provider value.
    if status == 400 and trade_request.get("action") in {"buy", "sell"} and "pool" not in trade_request:
        candidate_request = {**trade_request, "pool": "raydium"}
        candidate_raw, candidate_status, candidate_content_type = await _pumpportal_post_unsigned(
            session, trade_url, json_payload=candidate_request,
        )
        if candidate_status == 400:
            candidate_raw, candidate_status, candidate_content_type = await _pumpportal_post_unsigned(
                session, trade_url, form_payload=candidate_request,
            )
        if candidate_status == 200:
            trade_request["pool"] = "raydium"
            raw, status, content_type = candidate_raw, candidate_status, candidate_content_type
        else:
            candidate_detail = candidate_raw.decode("utf-8", "replace")
            candidate_detail = candidate_detail.replace(str(trade_request.get("publicKey") or ""), "[wallet]")
            candidate_detail = candidate_detail.replace(str(trade_request.get("mint") or ""), "[mint]")
            candidate_detail = re.sub(r"https?://\S+", "[url]", candidate_detail)
            candidate_detail = " ".join(candidate_detail.split())[:240] or "empty_error_body"
            log.warning(
                "PumpPortal documented Raydium fallback rejected side=%s mint=%s http=%s content_type=%s provider_error=%s",
                trade_request.get("action"), str(trade_request.get("mint") or "")[:48],
                candidate_status, candidate_content_type, candidate_detail,
            )

    if status != 200:
        if status == 400:
            log.warning(
                "PumpPortal HTTP 400 configuration diagnostic auth_mode=%s pool=%s",
                "keyed" if api_key_configured else "keyless",
                str(trade_request.get("pool") or "default")[:24],
            )
        # Capture only a short, redacted provider diagnostic; never log wallet
        # material, full request data, transaction bytes, or endpoint headers.
        detail = raw.decode("utf-8", "replace")
        detail = detail.replace(str(trade_request.get("publicKey") or ""), "[wallet]")
        detail = detail.replace(str(trade_request.get("mint") or ""), "[mint]")
        detail = re.sub(r"https?://\S+", "[url]", detail)
        detail = " ".join(detail.split())[:240] or "empty_error_body"
        log.warning(
            "PumpPortal Local transaction build failed side=%s mint=%s http=%s content_type=%s provider_error=%s",
            trade_request.get("action"), str(trade_request.get("mint") or "")[:48],
            status, content_type, detail,
        )
        raise LiveExecutionError(f"pumpportal_http_{int(status)}")
    if not raw or len(raw) > 1_000_000:
        raise LiveExecutionError("pumpportal_transaction_payload_invalid")
    try:
        unsigned = VersionedTransaction.from_bytes(raw)
        message = unsigned.message
        resolved_keys = None
        if isinstance(message, MessageV0):
            resolved_keys = await _resolve_message_v0_account_keys(message)
            if trade_request.get("action") == "sell":
                original_message = message
                message = _append_pump_v2_remaining_account(
                    message, trade_request.get("mint"), resolved_keys, user_pubkey
                )
                if message is not original_message:
                    resolved_keys = list(message.account_keys) + list(resolved_keys[len(original_message.account_keys):])
        static_keys = list(message.account_keys)
        lookups = list(getattr(message, "address_table_lookups", []) or [])
        all_keys = resolved_keys if resolved_keys is not None else static_keys
        lookup_state = "resolved" if len(all_keys) >= len(static_keys) else "unavailable"
        for instruction in message.instructions:
            try:
                program_index = int(instruction.program_id_index)
                program_id = str(all_keys[program_index]) if program_index < len(all_keys) else "unknown"
                data = bytes(instruction.data)
                discriminator = data[:8].hex() if len(data) >= 8 else data.hex()
                account_indexes = list(bytes(instruction.accounts))
                account_count = len(account_indexes)
                router_program = "FAdo9NCw1ssek6Z6yeWzWjhLVsr8uiCwcWNUnKgzTnHe"
                if program_id == router_program:
                    account_map = [
                        f"{index}:{all_keys[index]}" if index < len(all_keys) else f"{index}:out_of_range"
                        for index in account_indexes[:64]
                    ]
                    log.info(
                        "PumpPortal router instruction side=%s mint=%s discriminator=%s accounts=%s account_map=%s static_keys=%s address_tables=%s alt_resolution=%s",
                        trade_request.get("action"), trade_request.get("mint"),
                        discriminator, account_count, account_map,
                        len(static_keys), len(lookups), lookup_state,
                    )
                elif program_id in {
                    "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P",
                    "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA",
                }:
                    log.info(
                        "PumpPortal tx instruction side=%s mint=%s program=%s discriminator=%s accounts=%s static_keys=%s address_tables=%s alt_resolution=%s",
                        trade_request.get("action"), trade_request.get("mint"),
                        program_id, discriminator, account_count,
                        len(static_keys), len(lookups), lookup_state,
                    )
            except Exception:
                log.info("PumpPortal tx instruction diagnostic unavailable")
        return message
    except LiveExecutionError:
        raise
    except Exception as exc:
        raise LiveExecutionError("transaction_build_failed") from exc


async def _build_unsigned_pumpportal_transaction(session, trade_request: dict, user_pubkey: Pubkey) -> bytes:
    """Return a zero-signature transaction suitable only for sigVerify=false simulation."""
    message = await _build_pumpportal_message(session, trade_request, user_pubkey)
    signatures = [Signature.default() for _ in range(message.header.num_required_signatures)]
    return bytes(VersionedTransaction.populate(message, signatures))


async def _build_signed_pumpportal_transaction(session, trade_request: dict, keypair: Keypair) -> bytes:
    """Build the amended PumpPortal message and sign the wallet's exact signer slot."""
    message = await _build_pumpportal_message(session, trade_request, keypair.pubkey())
    required = int(message.header.num_required_signatures)
    signer_keys = list(message.account_keys[:required])
    if required != 1 or signer_keys[0] != keypair.pubkey():
        log.warning(
            "PumpPortal transaction signer layout unsupported required=%s wallet_index=%s",
            required, signer_keys.index(keypair.pubkey()) if keypair.pubkey() in signer_keys else None,
        )
        raise LiveExecutionError("pumpportal_unsupported_signer_layout")
    signatures = [Signature.default() for _ in range(required)]
    unsigned = VersionedTransaction.populate(message, signatures)
    encoded = base64.b64encode(bytes(unsigned)).decode("ascii")
    return _sign_versioned_transaction(encoded, keypair, "pumpportal")



def _jupiter_api_key() -> str:
    key = os.getenv("JUPITER_API_KEY", "").strip()
    if not key:
        raise LiveExecutionDisabled("jupiter_api_key_not_configured")
    return key


async def _get_mint_decimals(mint: str, verified_decimals: int | None = None) -> int:
    if not MINT_RE.fullmatch(str(mint or "")):
        raise LiveExecutionError("invalid_token_mint")
    if isinstance(verified_decimals, int) and not isinstance(verified_decimals, bool) and 0 <= verified_decimals <= 18:
        return verified_decimals
    result = await _solana_rpc_call(
        "getTokenSupply", [mint, {"commitment": "confirmed"}]
    )
    value = result.get("value") if isinstance(result, dict) else None
    decimals = value.get("decimals") if isinstance(value, dict) else None
    if not isinstance(decimals, int) or isinstance(decimals, bool) or not 0 <= decimals <= 18:
        raise LiveExecutionError("token_decimals_unavailable")
    return decimals


def _token_amount_to_base_units(amount: float | Decimal, decimals: int) -> str:
    try:
        quantity = Decimal(str(amount))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise LiveExecutionError("invalid_jupiter_sell_amount") from exc
    if not quantity.is_finite() or quantity <= 0 or not 0 <= decimals <= 18:
        raise LiveExecutionError("invalid_jupiter_sell_amount")
    raw = (quantity * (Decimal(10) ** decimals)).to_integral_value(rounding=ROUND_DOWN)
    if raw <= 0:
        raise LiveExecutionError("jupiter_sell_amount_below_token_precision")
    return str(int(raw))


SPL_TOKEN_PROGRAM_ID = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"


def _dex_exact_sol_lamports(amount) -> str:
    try:
        value = Decimal(str(amount)) * Decimal(1_000_000_000)
        if not value.is_finite() or value <= 0 or value != value.to_integral_value():
            raise ValueError("invalid precision")
        return str(int(value))
    except (TypeError, ValueError, InvalidOperation) as exc:
        raise LiveExecutionError("invalid_jupiter_buy_amount") from exc


TOKEN_2022_PROGRAM_ID = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
DEX_SAFE_TOKEN_2022_MINT_EXTENSIONS = {18, 19}  # MetadataPointer, TokenMetadata


def _validate_dex_mint_account(mint: str, value: object) -> int:
    """Accept immutable SPL mints and Token-2022 with metadata-only extensions."""
    if (not isinstance(value, dict) or value.get("owner") not in
            (SPL_TOKEN_PROGRAM_ID, TOKEN_2022_PROGRAM_ID) or value.get("executable") is True):
        raise LiveExecutionDisabled("dex_mint_layout_unverified")
    data = value.get("data")
    if (not isinstance(data, list) or len(data) != 2 or data[1] != "base64"
            or not isinstance(data[0], str)):
        raise LiveExecutionDisabled("dex_mint_layout_unverified")
    try:
        raw = base64.b64decode(data[0], validate=True)
    except (ValueError, TypeError) as exc:
        raise LiveExecutionDisabled("dex_mint_layout_unverified") from exc
    if not 82 <= len(raw) <= 8192 or raw[45] != 1 or raw[44] > 18:
        raise LiveExecutionDisabled("dex_mint_layout_unverified")
    mint_authority = int.from_bytes(raw[0:4], "little")
    freeze_authority = int.from_bytes(raw[46:50], "little")
    if mint_authority not in (0, 1) or freeze_authority not in (0, 1):
        raise LiveExecutionDisabled("dex_mint_layout_unverified")
    if mint_authority or freeze_authority:
        raise LiveExecutionDisabled("dex_mint_authority_active")
    if value["owner"] == SPL_TOKEN_PROGRAM_ID:
        if len(raw) != 82:
            raise LiveExecutionDisabled("dex_mint_layout_unverified")
    elif len(raw) > 82:
        if len(raw) < 166 or any(raw[82:165]) or raw[165] != 1:
            raise LiveExecutionDisabled("dex_mint_layout_unverified")
        pos, seen = 166, set()
        while pos < len(raw):
            if not any(raw[pos:]):
                break
            if len(raw) - pos < 4:
                raise LiveExecutionDisabled("dex_mint_layout_unverified")
            ext = int.from_bytes(raw[pos:pos+2], "little")
            size = int.from_bytes(raw[pos+2:pos+4], "little")
            pos += 4
            if ext not in DEX_SAFE_TOKEN_2022_MINT_EXTENSIONS:
                raise LiveExecutionDisabled("dex_mint_extension_unsafe")
            if ext in seen or size <= 0 or pos + size > len(raw):
                raise LiveExecutionDisabled("dex_mint_layout_unverified")
            if ext == 18 and size != 64:
                raise LiveExecutionDisabled("dex_mint_layout_unverified")
            if ext == 19 and (size < 80 or raw[pos+32:pos+64] != bytes(Pubkey.from_string(mint))):
                raise LiveExecutionDisabled("dex_mint_layout_unverified")
            seen.add(ext)
            pos += size
    return raw[44]


async def _get_dex_mint_decimals(mint: str) -> int:
    result = await _solana_rpc_call("getAccountInfo", [mint, {"encoding": "base64", "commitment": "confirmed"}])
    return _validate_dex_mint_account(mint, result.get("value") if isinstance(result, dict) else None)


def _validate_dex_exact_in_quote(order: dict, *, input_mint: str, output_mint: str,
                                 amount_raw: str, max_slippage_bps: int) -> tuple[int, int]:
    """Reject mismatched mints/amounts, excessive impact or an unprotected quote."""
    if (not isinstance(order, dict) or order.get("inputMint") != input_mint
            or order.get("outputMint") != output_mint or str(order.get("inAmount")) != amount_raw
            or order.get("swapMode") != "ExactIn"
            or not isinstance(order.get("routePlan"), list) or not order["routePlan"]):
        raise LiveExecutionError("jupiter_dex_quote_mismatch")
    try:
        output, minimum = int(str(order.get("outAmount"))), int(str(order.get("otherAmountThreshold")))
        slip = Decimal(str(order.get("slippageBps")))
        impact = Decimal(str(order.get("priceImpact")))
        floor = output * (10000-int(max_slippage_bps)) // 10000
        if (output <= 0 or minimum <= 0 or minimum > output or minimum < floor
                or not slip.is_finite() or not 0 <= slip <= max_slippage_bps
                or not impact.is_finite()):
            raise ValueError("quote quality")
    except (TypeError, ValueError, InvalidOperation) as exc:
        raise LiveExecutionError("jupiter_dex_quote_quality_rejected") from exc
    return output, minimum


def _validate_dex_buy_economics(order: dict, *, mint: str, amount, decimals: int,
                                max_slippage_bps: int, entry_reference_price_sol, public_key: str,
                                require_reference_price: bool = True) -> int:
    raw = _dex_exact_sol_lamports(amount)
    output, minimum = _validate_dex_exact_in_quote(order, input_mint=SOL_MINT, output_mint=mint,
                                                   amount_raw=raw, max_slippage_bps=max_slippage_bps)
    if require_reference_price:
        try:
            reference = Decimal(str(entry_reference_price_sol))
            quote_price = (Decimal(raw) / Decimal(1_000_000_000)) / (Decimal(output) / (Decimal(10) ** decimals))
            if not reference.is_finite() or reference <= 0 or quote_price > reference * (1 + Decimal(max_slippage_bps) / 10000):
                raise LiveExecutionError("jupiter_buy_reference_price_rejected")
        except (TypeError, ValueError, InvalidOperation) as exc:
            raise LiveExecutionError("jupiter_buy_reference_price_rejected") from exc

    for field, payer, cap, error_code in (
        ("signatureFeeLamports", "signatureFeePayer", 50_000, "jupiter_buy_signature_fee_exceeded"),
        ("prioritizationFeeLamports", "prioritizationFeePayer", 1_000, "jupiter_buy_priority_fee_exceeded"),
        ("rentFeeLamports", "rentFeePayer", 5_000_000, "jupiter_buy_rent_fee_exceeded"),
    ):
        raw_fee = order.get(field)
        fee_payer = order.get(payer)
        try:
            if raw_fee is None:
                if fee_payer not in (None, ""):
                    raise ValueError("fee amount missing")
                value = Decimal(0)
            else:
                value = Decimal(str(raw_fee))
            if not value.is_finite() or value < 0:
                raise ValueError("invalid fee")
            if fee_payer in (None, "", public_key) and value > cap:
                raise LiveExecutionError(error_code)
        except (TypeError, ValueError, InvalidOperation) as exc:
            raise LiveExecutionError(error_code) from exc
    return minimum


async def _check_dex_reverse_quote(*, mint: str, quoted_tokens_raw: int, buy_lamports: str,
                                  max_slippage_bps: int,
                                  minimum_round_trip_ratio: Decimal = Decimal("0.97")) -> None:
    # Use the BUY quote's expected output, not its slippage-reduced minimum.
    # Passing otherAmountThreshold here applies the BUY slippage haircut a second
    # time before evaluating the reverse SELL route.
    # Quote only (no taker, no transaction); a future sale still is not guaranteed.
    # Retry one transient provider/network failure before classifying it as unavailable.
    params = {"inputMint": mint, "outputMint": SOL_MINT, "amount": str(quoted_tokens_raw),
              "slippageBps": str(max_slippage_bps)}
    quote = None
    for attempt in range(2):
        try:
            async with ClientSession(timeout=ClientTimeout(total=5, connect=2)) as session:
                async with session.get(JUPITER_SWAP_V2_URL + "/order", params=params,
                                       headers={"x-api-key": _jupiter_api_key()}) as response:
                    if response.status == 200:
                        quote = await response.json(content_type=None)
                        break
                    if response.status == 429 or response.status >= 500:
                        if attempt == 0:
                            await asyncio.sleep(0.2)
                            continue
                    raise LiveExecutionError("jupiter_dex_reverse_quote_unavailable")
        except LiveExecutionError:
            raise
        except Exception as exc:
            if attempt == 0:
                await asyncio.sleep(0.2)
                continue
            raise LiveExecutionError("jupiter_dex_reverse_quote_unavailable") from exc
    if not isinstance(quote, dict):
        raise LiveExecutionError("jupiter_dex_reverse_quote_unavailable")
    output, _ = _validate_dex_exact_in_quote(quote, input_mint=mint, output_mint=SOL_MINT,
                                             amount_raw=str(quoted_tokens_raw), max_slippage_bps=max_slippage_bps)
    try:
        minimum_round_trip_ratio = Decimal(str(minimum_round_trip_ratio))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise LiveExecutionError("jupiter_dex_reverse_quote_unavailable") from exc
    if not minimum_round_trip_ratio.is_finite() or not Decimal("0") <= minimum_round_trip_ratio <= Decimal("1"):
        raise LiveExecutionError("jupiter_dex_reverse_quote_unavailable")
    round_trip_floor = Decimal(buy_lamports) * minimum_round_trip_ratio
    if Decimal(output) < round_trip_floor:
        ratio_pct = (Decimal(output) / Decimal(buy_lamports) * Decimal(100)) if Decimal(buy_lamports) > 0 else Decimal(0)
        floor_pct = minimum_round_trip_ratio * Decimal(100)
        log.warning(
            "Jupiter DEX reverse-route cost gate mint=%s reverse_out_lamports=%s buy_in_lamports=%s round_trip_pct=%s floor_pct=%s",
            mint, output, buy_lamports, str(ratio_pct.quantize(Decimal("0.01"))), str(floor_pct.quantize(Decimal("0.01"))),
        )
        raise LiveExecutionError("jupiter_dex_round_trip_too_expensive")


def _jupiter_order_query_params(
    *, input_mint: str, output_mint: str, amount_raw: str,
    taker: str, slippage_bps: int, fee_lamports: int,
) -> dict:
    """Build Jupiter v2 query parameters using documented scalar types."""
    params = {
        "inputMint": input_mint,
        "outputMint": output_mint,
        "amount": amount_raw,
        "taker": taker,
        # Jupiter v2 schema defines these as numbers, not strings.
        "slippageBps": int(slippage_bps),
    }
    if fee_lamports > 0:
        params["priorityFeeLamports"] = int(fee_lamports)
        params["broadcastFeeType"] = "maxCap"
    return params


def _jupiter_safe_error_suffix(payload: object, provider_error: object) -> str:
    """Return only an allowlisted provider error category for diagnostics."""
    provider_code = payload.get("errorCode") or payload.get("code") if isinstance(payload, dict) else None
    if isinstance(provider_code, (str, int)) and not isinstance(provider_code, bool):
        candidate_code = re.sub(r"[^a-zA-Z0-9_]+", "_", str(provider_code).lower()).strip("_")
        if re.fullmatch(r"[a-z0-9_]{1,48}", candidate_code):
            return "_" + candidate_code
    if isinstance(provider_error, str):
        normalized_error = provider_error.lower()
        known_reasons = (
            ("token_not_tradable", ("not tradable", "token is not tradable")),
            ("no_route", ("no route", "route not found")),
            ("insufficient_liquidity", ("insufficient liquidity",)),
            ("invalid_amount", ("invalid amount", "amount is invalid")),
            ("amount_too_small", ("amount too small", "below minimum")),
            ("slippage", ("slippage",)),
            ("unauthorized", ("unauthorized", "invalid api key")),
            ("rate_limited", ("rate limit", "too many requests")),
            ("unsupported_token", ("unsupported token", "unsupported mint")),
        )
        reason = next(
            (name for name, phrases in known_reasons
             if any(phrase in normalized_error for phrase in phrases)),
            "provider_rejected",
        )
        return "_" + reason
    return "_provider_rejected"


def _decode_base58_instruction_data(value: str) -> bytes:
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    number = 0
    for char in value:
        number = number * 58 + alphabet.index(char)
    decoded = number.to_bytes((number.bit_length() + 7) // 8, "big") if number else b""
    return bytes([0]) * (len(value) - len(value.lstrip("1"))) + decoded


async def _validate_jupiter_pump_v3_quote_simulation(
    order: dict, simulation: dict, *, mint: str, quote_mint: str,
) -> None:
    """Require a simulated Pump bonding-curve V3 BUY with the exact quote mint."""
    encoded = order.get("transaction") if isinstance(order, dict) else None
    if not isinstance(encoded, str) or not encoded:
        raise LiveExecutionError("jupiter_order_transaction_unavailable")
    if not isinstance(simulation, dict) or simulation.get("ok") is not True:
        raise LiveExecutionError("jupiter_pump_v3_simulation_unverified")
    try:
        transaction = VersionedTransaction.from_bytes(base64.b64decode(encoded, validate=True))
        message = transaction.message
        resolved = (
            await _resolve_message_v0_account_keys(message)
            if isinstance(message, MessageV0) else list(message.account_keys)
        )
        pump_program = Pubkey.from_string("6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P")
        base_mint = Pubkey.from_string(mint)
        quote_key = Pubkey.from_string(quote_mint)
        allowed_discriminators = {
            bytes([7, 5, 29, 196, 245, 23, 101, 80]),       # buy_v3
            bytes([225, 247, 80, 30, 213, 179, 132, 136]),  # buy_exact_quote_in_v3
        }

        def matches(program_index, accounts, data):
            if (not isinstance(program_index, int) or isinstance(program_index, bool)
                    or not 0 <= program_index < len(resolved)
                    or resolved[program_index] != pump_program
                    or not isinstance(accounts, (list, tuple))
                    or len(accounts) != 17):
                return False
            if any(not isinstance(index, int) or isinstance(index, bool)
                   or not 0 <= index < len(resolved) for index in accounts):
                return False
            account_keys = [resolved[index] for index in accounts]
            return (
                account_keys[1] == base_mint
                and account_keys[2] == quote_key
                and isinstance(data, bytes)
                and data[:8] in allowed_discriminators
            )

        for instruction in message.instructions:
            if matches(
                int(instruction.program_id_index),
                [int(index) for index in bytes(instruction.accounts)],
                bytes(instruction.data),
            ):
                return

        groups = simulation.get("innerInstructions")
        if isinstance(groups, list):
            for group in groups:
                if not isinstance(group, dict):
                    continue
                instructions = group.get("instructions")
                if not isinstance(instructions, list):
                    continue
                for instruction in instructions:
                    if not isinstance(instruction, dict):
                        continue
                    data = instruction.get("data")
                    if not isinstance(data, str):
                        continue
                    try:
                        decoded = _decode_base58_instruction_data(data)
                    except (ValueError, KeyError):
                        continue
                    if matches(
                        instruction.get("programIdIndex"),
                        instruction.get("accounts"),
                        decoded,
                    ):
                        return
    except LiveExecutionError:
        raise
    except Exception as exc:
        raise LiveExecutionError("jupiter_pump_v3_route_unverified") from exc
    raise LiveExecutionError("jupiter_pump_v3_usdc_route_missing")


async def _jupiter_get_order(
    *, public_key: str, mint: str, amount: float, max_slippage_bps: int,
    priority_fee_sol: float | None = None,
    side: str = "sell",
    verified_token_decimals: int | None = None,
) -> dict:
    """Get one fresh Jupiter v2 order; this function never signs or broadcasts."""
    if not re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{32,44}", str(public_key or "")):
        raise LiveExecutionError("invalid_wallet_public_key")
    if not MINT_RE.fullmatch(str(mint or "")):
        raise LiveExecutionError("invalid_token_mint")
    if not 1 <= int(max_slippage_bps) <= 5000:
        raise LiveExecutionError("invalid_stored_slippage")
    api_key = _jupiter_api_key()
    if side == "buy":
        amount_raw = _dex_exact_sol_lamports(amount)
        input_mint, output_mint = SOL_MINT, mint
    elif side == "sell":
        decimals = await _get_mint_decimals(mint, verified_token_decimals)
        amount_raw = _token_amount_to_base_units(amount, decimals)
        input_mint, output_mint = mint, SOL_MINT
    else:
        raise LiveExecutionError("invalid_jupiter_side")
    fee_sol = 0.000001 if priority_fee_sol is None else float(priority_fee_sol)
    if not math.isfinite(fee_sol) or fee_sol < 0 or fee_sol > 0.000001:
        raise LiveExecutionError("invalid_jupiter_priority_fee")
    fee_lamports = int(fee_sol * 1_000_000_000)
    params = _jupiter_order_query_params(
        input_mint=input_mint, output_mint=output_mint, amount_raw=amount_raw,
        taker=public_key, slippage_bps=max_slippage_bps, fee_lamports=fee_lamports,
    )
    global _JUPITER_ORDER_COOLDOWN_UNTIL, _JUPITER_ORDER_NEXT_REQUEST_AT
    timeout = ClientTimeout(total=18, connect=5)
    async with ClientSession(timeout=timeout) as session:
        # A single in-process gate prevents simultaneous positions from
        # exhausting the organisation-wide /order rate limit together.
        async with _JUPITER_ORDER_LOCK:
            cooldown_remaining = _JUPITER_ORDER_COOLDOWN_UNTIL - time.time()
            if cooldown_remaining > 0:
                raise LiveExecutionError("jupiter_order_rate_limited_cooldown")
            spacing_remaining = _JUPITER_ORDER_NEXT_REQUEST_AT - time.monotonic()
            if spacing_remaining > 0:
                await asyncio.sleep(spacing_remaining)
            # Recheck after waiting: a preceding request may have established
            # a provider cooldown while this caller was queued.
            cooldown_remaining = _JUPITER_ORDER_COOLDOWN_UNTIL - time.time()
            if cooldown_remaining > 0:
                raise LiveExecutionError("jupiter_order_rate_limited_cooldown")
            _JUPITER_ORDER_NEXT_REQUEST_AT = time.monotonic() + _JUPITER_ORDER_MIN_INTERVAL_SECONDS
            async with session.get(
                JUPITER_SWAP_V2_URL + "/order",
                params=params,
                headers={"x-api-key": api_key},
            ) as response:
                response_headers = response.headers
                response_body = await response.read()
                try:
                    payload = json.loads(response_body.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    payload = None
                if response.status == 429:
                    delay = _jupiter_rate_limit_delay(response_headers)
                    _JUPITER_ORDER_COOLDOWN_UNTIL = max(
                        _JUPITER_ORDER_COOLDOWN_UNTIL, time.time() + delay
                    )
                    remaining = response_headers.get("x-ratelimit-remaining", "unavailable")
                    reset = response_headers.get("x-ratelimit-reset", "unavailable")
                    request_id = (
                        response_headers.get("x-api-gateway-request-id")
                        or response_headers.get("x-request-id")
                        or "unavailable"
                    )
                    log.warning(
                        "Jupiter v2 order rate limit; shared cooldown_s=%.1f remaining=%s reset=%s request_id=%s",
                        delay, str(remaining)[:24], str(reset)[:24],
                        re.sub(r"[^A-Za-z0-9_.:-]+", "_", str(request_id))[:80],
                    )
                if response.status != 200:
                    # Log only provider error fields (never headers, API keys, or transaction data).
                    if isinstance(payload, dict):
                        provider_error = payload.get("error") or payload.get("message") or payload.get("code")
                        if isinstance(provider_error, (dict, list)):
                            provider_error = json.dumps(provider_error, ensure_ascii=True, separators=(",", ":"))
                        provider_error = str(provider_error or "unspecified")[:320]
                    else:
                        provider_error = "non_json_error_response"
                    safe_code = _jupiter_safe_error_suffix(payload, provider_error)
                    log.warning(
                        "Jupiter v2 order rejected http=%s provider_error=%s provider_code=%s",
                        response.status, provider_error, safe_code.lstrip("_") or "unavailable",
                    )
                    raise LiveExecutionError("jupiter_order_http_" + str(response.status) + safe_code)
    if not isinstance(payload, dict):
        raise LiveExecutionError("jupiter_order_response_invalid")
    transaction = payload.get("transaction")
    request_id = payload.get("requestId")
    if (
        str(payload.get("inputMint") or "") != input_mint
        or str(payload.get("outputMint") or "") != output_mint
        or str(payload.get("taker") or "") != public_key
        or str(payload.get("inAmount") or "") != amount_raw
    ):
        raise LiveExecutionError("jupiter_order_quote_mismatch")
    try:
        if int(str(payload.get("outAmount") or "0")) <= 0:
            raise ValueError("non-positive output")
    except (TypeError, ValueError) as exc:
        raise LiveExecutionError("jupiter_order_output_amount_invalid") from exc
    if not isinstance(transaction, str) or not transaction or not isinstance(request_id, str) or not request_id:
        # Do not log provider text: it can contain request metadata.
        raise LiveExecutionError("jupiter_order_transaction_unavailable")
    try:
        raw = base64.b64decode(transaction, validate=True)
        if not raw or len(raw) > 1_000_000:
            raise ValueError("invalid transaction length")
        unsigned = VersionedTransaction.from_bytes(raw)
        message = unsigned.message
        required = int(message.header.num_required_signatures)
        signer_keys = list(message.account_keys[:required])
        if Pubkey.from_string(public_key) not in signer_keys:
            raise LiveExecutionError("jupiter_order_wallet_not_required_signer")
        expected_input = amount_raw
        if str(payload.get("inAmount") or "") != expected_input:
            raise LiveExecutionError("jupiter_order_input_amount_mismatch")
    except LiveExecutionError:
        raise
    except Exception as exc:
        raise LiveExecutionError("jupiter_order_transaction_invalid") from exc
    return payload


def _manual_jupiter_cost(order: dict) -> int:
    """Conservative SOL cost; unknown fee fields must never authorize conversion."""
    costs = []
    for name in ("signatureFeeLamports", "prioritizationFeeLamports", "rentFeeLamports"):
        value = order.get(name)
        if type(value) is not int or value < 0:
            raise LiveExecutionError("manual_conversion_cost_unavailable")
        costs.append(value)
    return sum(costs)


async def _simulate_jupiter_order(order: dict) -> dict:
    """Simulate the exact unsigned Jupiter v2 transaction through read-only RPC."""
    encoded = order.get("transaction") if isinstance(order, dict) else None
    if not isinstance(encoded, str) or not encoded:
        raise LiveExecutionError("jupiter_order_transaction_unavailable")
    try:
        raw = base64.b64decode(encoded, validate=True)
        if not raw or len(raw) > 1_000_000:
            raise ValueError("invalid transaction length")
        VersionedTransaction.from_bytes(raw)
    except Exception as exc:
        raise LiveExecutionError("jupiter_order_transaction_invalid") from exc
    result = await _solana_rpc_call(
        "simulateTransaction",
        [encoded, {
            "encoding": "base64",
            "commitment": "confirmed",
            "sigVerify": False,
            "replaceRecentBlockhash": True,
            "innerInstructions": True,
        }],
    )
    value = result.get("value") if isinstance(result, dict) else None
    if not isinstance(value, dict) or "err" not in value:
        raise LiveExecutionError("jupiter_simulation_response_invalid")
    logs = value.get("logs") if isinstance(value.get("logs"), list) else []
    return {
        "ok": value.get("err") is None,
        "error": value.get("err"),
        "logs": [str(line)[:500] for line in logs[:120]],
        "innerInstructions": value.get("innerInstructions") if isinstance(value.get("innerInstructions"), list) else [],
        "unitsConsumed": value.get("unitsConsumed") if isinstance(value.get("unitsConsumed"), int) else None,
        "outAmount": str(order.get("outAmount") or ""),
        "minAmountOut": str(order.get("otherAmountThreshold") or ""),
        "router": str(order.get("router") or ""),
        "priceImpact": order.get("priceImpact"),
        "manualCostLamports": (sum(order[k] for k in ("signatureFeeLamports", "prioritizationFeeLamports", "rentFeeLamports"))
                               if all(type(order.get(k)) is int and order[k] >= 0 for k in ("signatureFeeLamports", "prioritizationFeeLamports", "rentFeeLamports")) else None),
    }


async def simulate_jupiter_sell(
    *, public_key: str, mint: str, amount: float,
    max_slippage_bps: int, priority_fee_sol: float | None = None, pool: str = "jupiter",
    verified_token_decimals: int | None = None,
) -> dict:
    """Obtain and simulate an unsigned Jupiter v2 SELL; never accesses wallet secrets."""
    order = await _jupiter_get_order(
        public_key=public_key,
        mint=mint,
        amount=amount,
        max_slippage_bps=max_slippage_bps,
        priority_fee_sol=priority_fee_sol,
        verified_token_decimals=verified_token_decimals,
    )
    return await _simulate_jupiter_order(order)


def _sign_versioned_transaction(encoded_transaction: str, keypair: Keypair, provider: str) -> bytes:
    """Partially sign the wallet's matching signer slot and preserve every other slot."""
    prefix = re.sub(r"[^a-z0-9_]+", "_", str(provider or "trade").lower())
    try:
        raw = base64.b64decode(encoded_transaction, validate=True)
        unsigned = VersionedTransaction.from_bytes(raw)
        message = unsigned.message
        required = int(message.header.num_required_signatures)
        signer_keys = list(message.account_keys[:required])
        try:
            signer_index = signer_keys.index(keypair.pubkey())
        except ValueError as exc:
            raise LiveExecutionError(prefix + "_order_wallet_not_required_signer") from exc
        signatures = list(unsigned.signatures)
        if len(signatures) != required:
            raise LiveExecutionError(prefix + "_transaction_signature_slots_invalid")
        signatures[signer_index] = keypair.sign_message(to_bytes_versioned(message))
        signed = VersionedTransaction.populate(message, signatures)
        if signed.signatures[signer_index] == Signature.default():
            raise LiveExecutionError(prefix + "_wallet_signature_missing")
        return bytes(signed)
    except LiveExecutionError:
        raise
    except Exception as exc:
        raise LiveExecutionError(prefix + "_transaction_signing_failed") from exc


def _replace_unsigned_transaction_blockhash(raw: bytes, blockhash: str, keypair: Keypair) -> bytes:
    """Replace a recent blockhash only when no other signer has signed the message."""
    try:
        transaction = VersionedTransaction.from_bytes(raw)
        message = transaction.message
        required = int(message.header.num_required_signatures)
        signer_keys = list(message.account_keys[:required])
        if keypair.pubkey() not in signer_keys:
            raise LiveExecutionError("pump_blockhash_wallet_not_required_signer")
        wallet_index = signer_keys.index(keypair.pubkey())
        signatures = list(transaction.signatures)
        if len(signatures) != required:
            raise LiveExecutionError("pump_blockhash_signature_slots_invalid")
        if any(sig != Signature.default() for index, sig in enumerate(signatures) if index != wallet_index):
            raise LiveExecutionError("pump_blockhash_external_signature_present")
        recent_blockhash = Hash.from_string(blockhash)
        if isinstance(message, MessageV0):
            refreshed_message = MessageV0(
                message.header, message.account_keys, recent_blockhash,
                message.instructions, message.address_table_lookups,
            )
        else:
            refreshed_message = Message(
                message.header, message.account_keys, recent_blockhash, message.instructions,
            )
        unsigned = VersionedTransaction.populate(
            refreshed_message, [Signature.default()] * required,
        )
        encoded = base64.b64encode(bytes(unsigned)).decode("ascii")
        return _sign_versioned_transaction(encoded, keypair, "pumpportal")
    except LiveExecutionError:
        raise
    except Exception as exc:
        raise LiveExecutionError("pump_blockhash_refresh_failed") from exc


async def _refresh_pump_buy_blockhash(signed_bytes: bytes, keypair: Keypair) -> bytes:
    """Get one fresh confirmed blockhash and re-sign the still-unbroadcast BUY."""
    result = await _solana_rpc_call("getLatestBlockhash", [{"commitment": "confirmed"}])
    value = result.get("value") if isinstance(result, dict) else None
    blockhash = value.get("blockhash") if isinstance(value, dict) else None
    last_valid_height = value.get("lastValidBlockHeight") if isinstance(value, dict) else None
    if not isinstance(blockhash, str) or not blockhash or not isinstance(last_valid_height, int):
        raise LiveExecutionError("pump_blockhash_refresh_unavailable")
    refreshed = _replace_unsigned_transaction_blockhash(signed_bytes, blockhash, keypair)
    log.info(
        "Pump BUY recent blockhash refreshed before broadcast last_valid_block_height=%s",
        last_valid_height,
    )
    return refreshed


def _sign_jupiter_transaction(encoded_transaction: str, keypair: Keypair) -> bytes:
    """Partially sign a Jupiter v2 transaction while preserving other signers."""
    return _sign_versioned_transaction(encoded_transaction, keypair, "jupiter")


async def _validate_dex_buy_quote_with_retry(
    order: dict, *, public_key: str, mint: str, amount: float, decimals: int,
    max_slippage_bps: int, priority_fee_sol: float | None, entry_reference_price_sol,
    require_reference_price: bool = True,
) -> tuple[dict, int, float]:
    """Validate a DEX buy quote; refresh exactly once for quote-quality rejection only."""
    quoted_at = time.monotonic()
    try:
        minimum = _validate_dex_buy_economics(
            order, mint=mint, amount=amount, decimals=decimals,
            max_slippage_bps=max_slippage_bps,
            entry_reference_price_sol=entry_reference_price_sol, public_key=public_key,
            require_reference_price=require_reference_price,
        )
    except LiveExecutionError as exc:
        if str(exc) != "jupiter_dex_quote_quality_rejected":
            raise
        order = await _jupiter_get_order(
            public_key=public_key, mint=mint, amount=amount,
            max_slippage_bps=max_slippage_bps, priority_fee_sol=priority_fee_sol,
            side="buy",
        )
        quoted_at = time.monotonic()
        minimum = _validate_dex_buy_economics(
            order, mint=mint, amount=amount, decimals=decimals,
            max_slippage_bps=max_slippage_bps,
            entry_reference_price_sol=entry_reference_price_sol, public_key=public_key,
            require_reference_price=require_reference_price,
        )
    return order, minimum, quoted_at


async def _guard_jupiter_buy_cost(signed_bytes: bytes, *, public_key: str, mint: str,
                                  amount: float, max_slippage_bps: int, raise_on_over_cap: bool = True) -> dict:
    """Measure swap spend excluding verified new-account rent; fail closed over cap."""
    try:
        transaction = VersionedTransaction.from_bytes(signed_bytes)
        message = transaction.message
        if isinstance(message, MessageV0):
            resolved_keys = await _resolve_message_v0_account_keys(message)
        else:
            resolved_keys = list(message.account_keys)
        account_keys = [str(key) for key in resolved_keys]
        if not account_keys or account_keys[0] != public_key or len(account_keys) > 100:
            raise LiveExecutionError("jupiter_buy_cost_check_unavailable")
        encoded = base64.b64encode(_simulation_only_bytes(signed_bytes)).decode("ascii")
        result = await _solana_rpc_call("simulateTransaction", [encoded, {
            "encoding": "base64",
            "commitment": "confirmed",
            "sigVerify": False,
            "replaceRecentBlockhash": False,
            "accounts": {"encoding": "base64", "addresses": account_keys},
        }])
        value = result.get("value") if isinstance(result, dict) else None
        if not isinstance(value, dict) or value.get("err") is not None:
            raise LiveExecutionError("jupiter_buy_cost_check_unavailable")
        cost, rent, gross_debit = _pump_buy_simulated_cost_components(
            value, public_key, mint,
        )
        cap = _pump_buy_cost_cap_lamports(amount, max_slippage_bps)
        log.info(
            "Jupiter BUY cost check mint=%s net_cost_lamports=%d token_account_rent_lamports=%d "
            "gross_debit_lamports=%d cap_lamports=%d",
            mint, cost, rent, gross_debit, cap,
        )
        # Permit verified rent for newly-created wallet-owned token accounts
        # in addition to the configured trade amount; all other debit remains spend.
        within_cap = cost <= cap
        if not within_cap and raise_on_over_cap:
            raise LiveExecutionError("jupiter_buy_cost_over_cap")
        return {"netCostLamports": int(cost), "tokenAccountRentLamports": int(rent),
                "grossDebitLamports": int(gross_debit), "capLamports": int(cap), "withinCap": within_cap}
    except LiveExecutionError:
        raise
    except Exception as exc:
        raise LiveExecutionError("jupiter_buy_cost_check_unavailable") from exc


async def diagnose_jupiter_buy_cost(*, public_key: str, secret_key_base58: str, mint: str,
                                 amount: float, max_slippage_bps: int,
                                 priority_fee_sol: float | None = None) -> dict:
    """Sign and simulate a Jupiter BUY for diagnostics; never broadcasts or creates an order."""
    if not re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{32,44}", str(public_key or "")):
        raise LiveExecutionError("invalid_wallet_public_key")
    if not MINT_RE.fullmatch(str(mint or "")):
        raise LiveExecutionError("invalid_token_mint")
    amount = _positive_amount(amount, "trade_amount")
    if not isinstance(max_slippage_bps, int) or not 1 <= max_slippage_bps <= 5000:
        raise LiveExecutionError("invalid_stored_slippage")
    try:
        keypair = Keypair.from_base58_string(secret_key_base58)
    except Exception as exc:
        raise LiveExecutionError("wallet_secret_invalid") from exc
    if str(keypair.pubkey()) != public_key:
        raise LiveExecutionError("wallet_key_mismatch")
    order = await _jupiter_get_order(public_key=public_key, mint=mint, amount=amount,
        max_slippage_bps=max_slippage_bps, priority_fee_sol=priority_fee_sol, side="buy")
    amount_raw = _dex_exact_sol_lamports(amount)
    quoted_tokens, _ = _validate_dex_exact_in_quote(order, input_mint=SOL_MINT, output_mint=mint,
        amount_raw=amount_raw, max_slippage_bps=max_slippage_bps)
    unsigned_simulation = await _simulate_jupiter_order(order)
    if unsigned_simulation.get("ok") is not True:
        raise LiveExecutionError("jupiter_diagnostic_unsigned_simulation_failed")
    await _check_dex_reverse_quote(mint=mint, quoted_tokens_raw=quoted_tokens, buy_lamports=amount_raw,
        max_slippage_bps=max_slippage_bps)
    signed_bytes = _sign_jupiter_transaction(str(order["transaction"]), keypair)
    cost = await _guard_jupiter_buy_cost(signed_bytes, public_key=public_key, mint=mint,
        amount=amount, max_slippage_bps=max_slippage_bps, raise_on_over_cap=False)
    return {"ok": True, "provider": "jupiter_v2", "mint": mint, "amountSol": str(amount),
        "quotedOutAmountRaw": str(order.get("outAmount") or ""),
        "minimumOutAmountRaw": str(order.get("otherAmountThreshold") or ""),
        "router": str(order.get("router") or ""), "cost": cost,
        "broadcast": False, "orderCreated": False}


async def execute_jupiter_local_trade(
    *,
    public_key: str,
    secret_key_base58: str,
    mint: str,
    side: str,
    amount: float,
    max_slippage_bps: int,
    priority_fee_sol: float | None = None,
    pool: str = "jupiter",
    entry_reference_price_sol=None,
    require_reference_price: bool = True,
    required_quote_mint: str | None = None,
    manual_min_out_lamports: int | None = None,
    before_broadcast=None,
    verified_token_decimals: int | None = None,
) -> dict:
    """Freshly quote, simulate, locally sign and execute one Jupiter v2 swap."""
    if not live_execution_enabled():
        raise LiveExecutionDisabled("live_execution_globally_disabled")
    if side not in {"buy", "sell"}:
        raise LiveExecutionDisabled("invalid_jupiter_side")
    if side == "buy" and not live_buy_enabled():
        raise LiveExecutionDisabled("live_buys_temporarily_disabled")
    try:
        keypair = Keypair.from_base58_string(secret_key_base58)
    except Exception as exc:
        raise LiveExecutionError("wallet_secret_invalid") from exc
    if str(keypair.pubkey()) != public_key:
        raise LiveExecutionError("wallet_key_mismatch")

    if side == "buy":
        decimals, order = await asyncio.gather(
            _get_dex_mint_decimals(mint),
            _jupiter_get_order(public_key=public_key, mint=mint, amount=amount,
                               max_slippage_bps=max_slippage_bps, priority_fee_sol=priority_fee_sol,
                               side="buy"),
        )
        order, min_tokens, quoted_at = await _validate_dex_buy_quote_with_retry(
            order, public_key=public_key, mint=mint, amount=amount, decimals=decimals,
            max_slippage_bps=max_slippage_bps, priority_fee_sol=priority_fee_sol,
            entry_reference_price_sol=entry_reference_price_sol,
            require_reference_price=require_reference_price,
        )

        # Retain reverse-route sellability preflight and unsigned simulation.
        simulation, _ = await asyncio.gather(
            _simulate_jupiter_order(order),
            _check_dex_reverse_quote(mint=mint, quoted_tokens_raw=int(str(order.get("outAmount") or "0")),
                                      buy_lamports=_dex_exact_sol_lamports(amount),
                                      max_slippage_bps=max_slippage_bps,
                                      **({"minimum_round_trip_ratio": Decimal("0")} if required_quote_mint else {})),
        )
        if time.monotonic()-quoted_at>5:
            raise LiveExecutionError("jupiter_dex_buy_quote_expired")
        if simulation.get("ok") is not True:
            raise LiveExecutionError("jupiter_dex_buy_preflight_failed")
        if required_quote_mint:
            await _validate_jupiter_pump_v3_quote_simulation(
                order, simulation, mint=mint, quote_mint=required_quote_mint,
            )
    else:
        try:
            order = await _jupiter_get_order(
                public_key=public_key, mint=mint, amount=amount,
                max_slippage_bps=max_slippage_bps, priority_fee_sol=priority_fee_sol,
                verified_token_decimals=verified_token_decimals,
            )
        except LiveExecutionError as exc:
            # /order is strictly unsigned, never /execute. A definite quote
            # rejection belongs to the existing bounded unsigned-preflight
            # retry path, not the generic five-minute execution cooldown.
            # Preserve the underlying provider code in logs and leave
            # transport/rate-limit/malformed response failures unchanged.
            if _jupiter_buy_error_allows_pumpportal_fallback(str(exc)):
                log.warning("Jupiter SELL unsigned order rejected mint=%s reason=%s", mint, str(exc))
                raise LiveExecutionError("jupiter_sell_preflight_failed") from exc
            raise
        simulation = await _simulate_jupiter_order(order)
        if simulation.get("ok") is not True:
            log.warning("Jupiter SELL unsigned simulation rejected mint=%s router=%s",
                        mint, str(order.get("router") or "unknown"))
            raise LiveExecutionError("jupiter_sell_preflight_failed")

    if manual_min_out_lamports is not None:
        if side != "sell" or before_broadcast is None:
            raise LiveExecutionError("manual_conversion_invalid")
        try:
            threshold = int(str(order.get("otherAmountThreshold") or "0"))
        except (TypeError, ValueError):
            threshold = 0
        if threshold < manual_min_out_lamports or manual_min_out_lamports <= 0:
            raise LiveExecutionError("manual_conversion_quote_changed")
        if threshold <= _manual_jupiter_cost(order):
            raise LiveExecutionError("manual_conversion_below_cost")

    signed_bytes = _sign_jupiter_transaction(str(order["transaction"]), keypair)
    if side == "buy":
        try:
            await _guard_jupiter_buy_cost(
                signed_bytes, public_key=public_key, mint=mint, amount=amount,
                max_slippage_bps=max_slippage_bps,
            )
        except LiveExecutionError as exc:
            code = str(exc)
            if code not in {"jupiter_buy_cost_over_cap", "jupiter_buy_cost_check_unavailable"}:
                raise
            # This is still pre-broadcast. Refresh once, re-run every quote,
            # reverse-route and cost check, and fail closed if still unsafe.
            log.warning("Jupiter BUY cost preflight rejected first quote; refreshing once mint=%s reason=%s",
                        mint, code)
            order = await _jupiter_get_order(
                public_key=public_key, mint=mint, amount=amount,
                max_slippage_bps=max_slippage_bps, priority_fee_sol=priority_fee_sol,
                side="buy",
            )
            order, min_tokens, quoted_at = await _validate_dex_buy_quote_with_retry(
                order, public_key=public_key, mint=mint, amount=amount, decimals=decimals,
                max_slippage_bps=max_slippage_bps, priority_fee_sol=priority_fee_sol,
                entry_reference_price_sol=entry_reference_price_sol,
                require_reference_price=require_reference_price,
            )
            simulation, _ = await asyncio.gather(
                _simulate_jupiter_order(order),
                _check_dex_reverse_quote(
                    mint=mint, quoted_tokens_raw=int(str(order.get("outAmount") or "0")),
                    buy_lamports=_dex_exact_sol_lamports(amount),
                    max_slippage_bps=max_slippage_bps,
                    **({"minimum_round_trip_ratio": Decimal("0")} if required_quote_mint else {}),
                ),
            )
            if time.monotonic() - quoted_at > 5:
                raise LiveExecutionError("jupiter_dex_buy_quote_expired")
            if simulation.get("ok") is not True:
                raise LiveExecutionError("jupiter_dex_buy_preflight_failed")
            if required_quote_mint:
                await _validate_jupiter_pump_v3_quote_simulation(
                    order, simulation, mint=mint, quote_mint=required_quote_mint,
                )
            signed_bytes = _sign_jupiter_transaction(str(order["transaction"]), keypair)
            await _guard_jupiter_buy_cost(
                signed_bytes, public_key=public_key, mint=mint, amount=amount,
                max_slippage_bps=max_slippage_bps,
            )
    signed_transaction = VersionedTransaction.from_bytes(signed_bytes)
    signature = None
    if signed_transaction.signatures:
        first_signature = signed_transaction.signatures[0]
        if first_signature != Signature.default():
            signature = str(first_signature)
    if signature and not re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{80,100}", signature):
        raise LiveExecutionError("jupiter_signed_signature_invalid")

    if side == "buy" and not signature:
        raise LiveExecutionError("jupiter_buy_signature_unavailable")
    if before_broadcast is not None:
        if not signature:
            raise LiveExecutionError("manual_conversion_signature_unavailable")
        # Must durably reserve the exact signature before submitting to Jupiter.
        await before_broadcast(signature, order.get("lastValidBlockHeight"))

    execute_payload = {
        "signedTransaction": base64.b64encode(signed_bytes).decode("ascii"),
        "requestId": order["requestId"],
    }
    if order.get("lastValidBlockHeight") is not None:
        execute_payload["lastValidBlockHeight"] = order["lastValidBlockHeight"]

    timeout = ClientTimeout(total=35, connect=6)
    try:
        async with ClientSession(timeout=timeout) as session:
            async with session.post(
                JUPITER_SWAP_V2_URL + "/execute",
                json=execute_payload,
                headers={
                    "x-api-key": _jupiter_api_key(),
                    "Content-Type": "application/json",
                },
            ) as response:
                payload = await response.json(content_type=None)
                if response.status != 200:
                    log.warning("Jupiter v2 execute returned http=%s; preserving unknown order", response.status)
                    return {
                        "signature": signature,
                        "status": "unknown",
                        "errorCode": "jupiter_execute_http_" + str(response.status),
                        "side": side,
                        "mint": mint,
                    }
    except Exception as exc:
        # Once the signed transaction is handed to /execute, a timeout is
        # ambiguous. Persist unknown and let the existing chain reconciler decide.
        log.warning("Jupiter v2 execute outcome unknown mint=%s error=%s", mint, type(exc).__name__)
        return {
            "signature": signature,
            "status": "unknown",
            "errorCode": "jupiter_execute_outcome_unknown",
            "side": side,
            "mint": mint,
        }

    if not isinstance(payload, dict):
        return {
            "signature": signature,
            "status": "unknown",
            "errorCode": "jupiter_execute_response_invalid",
            "side": side,
            "mint": mint,
        }
    returned_signature = str(payload.get("signature") or signature or "") or None
    if signature and returned_signature != signature:
        return {
            "signature": signature,
            "status": "unknown",
            "errorCode": "jupiter_signature_mismatch",
            "side": side,
            "mint": mint,
        }
    status = str(payload.get("status") or "").lower()
    code = payload.get("code")
    if status == "success" and code == 0 and returned_signature:
        return {
            "signature": returned_signature,
            "status": "confirmed",
            "errorCode": None,
            "side": side,
            "mint": mint,
            "inputAmount": str(payload.get("totalInputAmount") or ""),
            "outputAmount": str(payload.get("totalOutputAmount") or ""),
            "router": str(order.get("router") or ""),
        }
    if status == "failed" and side == "sell" and code == 6001:
        # Do not trust the provider's error alone as proof that no transaction
        # landed. Retry only after the returned signature is definitively failed
        # on-chain; confirmed or unknown signatures must be reconciled instead.
        try:
            chain_state = await fetch_signature_status(returned_signature) if returned_signature else None
        except Exception:
            chain_state = None
        if classify_signature_status(chain_state) != "failed":
            log.warning(
                "Jupiter SELL 6001 retry withheld pending definitive chain failure mint=%s",
                mint,
            )
            return {
                "signature": returned_signature,
                "status": "unknown",
                "errorCode": "jupiter_sell_6001_chain_outcome_unverified",
                "side": side,
                "mint": mint,
            }
        # Rebuild exactly once from a fresh quote, keeping configured slippage.
        retry_started = time.perf_counter()
        retry_broadcast_started = False
        log.warning(
            "Jupiter SELL slippage rejected; rebuilding once with fresh quote at unchanged slippage mint=%s",
            mint,
        )
        try:
            retry_order = await _jupiter_get_order(
                public_key=public_key,
                mint=mint,
                amount=amount,
                max_slippage_bps=max_slippage_bps,
                priority_fee_sol=priority_fee_sol,
            )
            retry_simulation = await _simulate_jupiter_order(retry_order)
            if retry_simulation.get("ok") is not True:
                log.warning(
                    "Jupiter SELL fresh-quote retry simulation rejected mint=%s",
                    mint,
                )
                return {
                    "signature": returned_signature,
                    "status": "failed",
                    "errorCode": "confirmed_sell_chain_failure" if signature and signature == returned_signature else "jupiter_sell_fresh_quote_preflight_failed",
                    "slot": chain_state.get("slot"),
                    "side": side,
                    "mint": mint,
                }
            retry_signed_bytes = _sign_jupiter_transaction(
                str(retry_order["transaction"]), keypair,
            )
            retry_signed = VersionedTransaction.from_bytes(retry_signed_bytes)
            retry_signature = None
            if retry_signed.signatures:
                first_retry_signature = retry_signed.signatures[0]
                if first_retry_signature != Signature.default():
                    retry_signature = str(first_retry_signature)
            if not retry_signature or not re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{80,100}", retry_signature):
                raise LiveExecutionError("jupiter_retry_signed_signature_invalid")
            retry_payload = {
                "signedTransaction": base64.b64encode(retry_signed_bytes).decode("ascii"),
                "requestId": retry_order["requestId"],
            }
            if retry_order.get("lastValidBlockHeight") is not None:
                retry_payload["lastValidBlockHeight"] = retry_order["lastValidBlockHeight"]
            retry_broadcast_started = True
            async with ClientSession(timeout=timeout) as retry_session:
                async with retry_session.post(
                    JUPITER_SWAP_V2_URL + "/execute",
                    json=retry_payload,
                    headers={
                        "x-api-key": _jupiter_api_key(),
                        "Content-Type": "application/json",
                    },
                ) as retry_response:
                    retry_payload_result = await retry_response.json(content_type=None)
                    retry_http = retry_response.status
            log.info(
                "Jupiter SELL fresh-quote retry response mint=%s http=%s elapsed_ms=%.1f",
                mint, retry_http, (time.perf_counter() - retry_started) * 1000.0,
            )
            if retry_http != 200 or not isinstance(retry_payload_result, dict):
                # The signed retry may have reached the provider. Keep its
                # signature and reconcile; never issue a third attempt.
                return {
                    "signature": retry_signature,
                    "status": "unknown",
                    "errorCode": "jupiter_sell_retry_outcome_unknown",
                    "side": side,
                    "mint": mint,
                }
            retry_status = str(retry_payload_result.get("status") or "").lower()
            retry_code = retry_payload_result.get("code")
            retry_returned_signature = str(
                retry_payload_result.get("signature") or retry_signature
            )
            if retry_returned_signature != retry_signature:
                return {
                    "signature": retry_signature,
                    "status": "unknown",
                    "errorCode": "jupiter_sell_retry_signature_mismatch",
                    "side": side,
                    "mint": mint,
                }
            if retry_status == "success" and retry_code == 0 and retry_returned_signature:
                return {
                    "signature": retry_returned_signature,
                    "status": "confirmed",
                    "errorCode": None,
                    "side": side,
                    "mint": mint,
                    "inputAmount": str(retry_payload_result.get("totalInputAmount") or ""),
                    "outputAmount": str(retry_payload_result.get("totalOutputAmount") or ""),
                    "router": str(retry_order.get("router") or ""),
                }
            if retry_status == "failed":
                retry_chain_state = await fetch_signature_status(retry_signature)
                if classify_signature_status(retry_chain_state) == "failed":
                    return {
                        "signature": retry_signature,
                        "status": "failed",
                        "errorCode": "confirmed_sell_chain_failure",
                        "slot": retry_chain_state.get("slot"),
                        "side": side,
                        "mint": mint,
                    }
                return {
                    "signature": retry_signature,
                    "status": "unknown",
                    "errorCode": "jupiter_sell_retry_chain_outcome_unverified",
                    "side": side,
                    "mint": mint,
                }
            return {
                "signature": retry_returned_signature,
                "status": "unknown",
                "errorCode": "jupiter_sell_retry_status_unknown",
                "side": side,
                "mint": mint,
            }
        except Exception as exc:
            log.warning(
                "Jupiter SELL fresh-quote retry failed mint=%s broadcast_started=%s error=%s",
                mint, retry_broadcast_started, type(exc).__name__,
            )
            return {
                "signature": retry_signature if retry_broadcast_started and "retry_signature" in locals() else returned_signature,
                "status": "unknown" if retry_broadcast_started else "failed",
                "errorCode": (
                    "jupiter_sell_retry_outcome_unknown" if retry_broadcast_started
                    else "confirmed_sell_chain_failure" if signature and signature == returned_signature
                    else "jupiter_sell_fresh_quote_retry_failed"
                ),
                "slot": None if retry_broadcast_started else chain_state.get("slot"),
                "side": side,
                "mint": mint,
            }

    if status == "failed" and side == "buy":
        try:
            chain = await fetch_signature_status(returned_signature) if returned_signature else None
        except Exception:
            chain = None
        definitive = classify_signature_status(chain) == "failed"
        return {"signature": returned_signature, "status": "failed" if definitive else "unknown",
                "errorCode": "jupiter_dex_buy_chain_failed" if definitive else "jupiter_dex_buy_outcome_unverified",
                "side": side, "mint": mint}
    if status == "failed" and side == "sell":
        # A provider-level failure is not sufficient proof that a signed SELL
        # did not land. Reconcile the exact signature before releasing the
        # position's SELL lock or allowing another attempt.
        try:
            chain_state = await fetch_signature_status(returned_signature) if returned_signature else None
        except Exception:
            chain_state = None
        chain_classification = classify_signature_status(chain_state)
        if chain_classification == "confirmed":
            return {
                "signature": returned_signature,
                "status": "confirmed",
                "errorCode": None,
                "side": side,
                "mint": mint,
                "inputAmount": str(payload.get("totalInputAmount") or ""),
                "outputAmount": str(payload.get("totalOutputAmount") or ""),
                "router": str(order.get("router") or ""),
            }
        if chain_classification == "failed":
            return {
                "signature": returned_signature,
                "status": "failed",
                "errorCode": "confirmed_sell_chain_failure",
                "slot": chain_state.get("slot") if isinstance(chain_state, dict) else None,
                "side": side,
                "mint": mint,
            }
        return {
            "signature": returned_signature,
            "status": "unknown",
            "errorCode": "jupiter_sell_chain_outcome_unverified",
            "side": side,
            "mint": mint,
        }
    if status == "failed":
        return {
            "signature": returned_signature,
            "status": "failed",
            "errorCode": "jupiter_execute_failed_" + str(code if code is not None else "unknown"),
            "side": side,
            "mint": mint,
        }
    return {
        "signature": returned_signature,
        "status": "unknown",
        "errorCode": "jupiter_execute_status_unknown",
        "side": side,
        "mint": mint,
    }




_SHRINE_RATE_LOCK = threading.Lock()
_SHRINE_NEXT_REQUEST_AT = 0.0
_SHRINE_RATE_LIMITED_UNTIL = 0.0
SHRINE_REQUEST_MIN_INTERVAL_SECONDS = 0.4
SHRINE_RATE_LIMIT_COOLDOWN_SECONDS = 30.0


def _reserve_shrine_request_slot() -> float:
    global _SHRINE_NEXT_REQUEST_AT
    with _SHRINE_RATE_LOCK:
        now = time.monotonic()
        if now < _SHRINE_RATE_LIMITED_UNTIL:
            raise LiveExecutionError("shrine_rate_limited_cooldown")
        scheduled = max(now, _SHRINE_NEXT_REQUEST_AT)
        _SHRINE_NEXT_REQUEST_AT = scheduled + SHRINE_REQUEST_MIN_INTERVAL_SECONDS
        return scheduled


async def _wait_for_shrine_request_slot() -> None:
    scheduled = _reserve_shrine_request_slot()
    delay = scheduled - time.monotonic()
    if delay > 0:
        await asyncio.sleep(delay)
    with _SHRINE_RATE_LOCK:
        if time.monotonic() < _SHRINE_RATE_LIMITED_UNTIL:
            raise LiveExecutionError("shrine_rate_limited_cooldown")


def _note_shrine_rate_limit() -> None:
    global _SHRINE_RATE_LIMITED_UNTIL
    with _SHRINE_RATE_LOCK:
        _SHRINE_RATE_LIMITED_UNTIL = time.monotonic() + SHRINE_RATE_LIMIT_COOLDOWN_SECONDS


def _shrine_headers() -> dict[str, str]:
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    api_key = os.getenv("SHRINE_API_KEY", "").strip()
    if api_key:
        headers["x-api-key"] = api_key
    return headers


async def _shrine_get_buy_order(
    *, public_key: str, mint: str, amount: float,
    max_slippage_bps: int, priority_fee_sol: float | None = None,
) -> dict:
    """Build an unsigned Shrine BUY transaction; signing remains local."""
    if not re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{32,44}", str(public_key or "")):
        raise LiveExecutionError("invalid_wallet_public_key")
    if not MINT_RE.fullmatch(str(mint or "")):
        raise LiveExecutionError("invalid_token_mint")
    if not 1 <= int(max_slippage_bps) <= 5000:
        raise LiveExecutionError("invalid_stored_slippage")
    try:
        quantity = Decimal(str(amount))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise LiveExecutionError("invalid_shrine_buy_amount") from exc
    if not quantity.is_finite() or quantity <= 0:
        raise LiveExecutionError("invalid_shrine_buy_amount")
    fee = float(os.getenv("SNIPER_PRIORITY_FEE_SOL", "0.000001")) if priority_fee_sol is None else float(priority_fee_sol)
    if not math.isfinite(fee) or fee < 0 or fee > 0.000001:
        raise LiveExecutionError("invalid_shrine_priority_fee")
    payload = {
        "action": "buy", "publicKey": public_key, "mint": mint,
        "amount": float(quantity), "slippage": int(max_slippage_bps) / 100.0,
        "priorityFee": fee,
    }
    await _wait_for_shrine_request_slot()
    timeout = ClientTimeout(total=18, connect=5)
    async with ClientSession(timeout=timeout) as session:
        async with session.post(
            SHRINE_SOL_API_URL + "/local-trade",
            json=payload, headers=_shrine_headers(),
        ) as response:
            data = await response.json(content_type=None)
            if response.status == 429:
                _note_shrine_rate_limit()
            if response.status != 200 or not isinstance(data, dict) or not isinstance(data.get("tx"), str):
                provider_error = str(
                    (data.get("error") or data.get("message") or "transaction_unavailable")
                    if isinstance(data, dict) else "invalid_response"
                )
                provider_error = re.sub(r"[^A-Za-z0-9_.:-]+", "_", provider_error)[:80]
                log.warning("Shrine BUY order rejected http=%s provider_error=%s", response.status, provider_error)
                raise LiveExecutionError("shrine_buy_" + provider_error)
    try:
        raw = base64.b64decode(data["tx"], validate=True)
        if not raw or len(raw) > 1_000_000:
            raise ValueError("invalid transaction length")
        unsigned = VersionedTransaction.from_bytes(raw)
        required = int(unsigned.message.header.num_required_signatures)
        signer_keys = list(unsigned.message.account_keys[:required])
        if Pubkey.from_string(public_key) not in signer_keys:
            raise LiveExecutionError("shrine_order_wallet_not_required_signer")
        if len(unsigned.signatures) != required:
            raise LiveExecutionError("shrine_transaction_signature_slots_invalid")
    except LiveExecutionError:
        raise
    except Exception as exc:
        raise LiveExecutionError("shrine_buy_transaction_invalid") from exc
    return data


async def _shrine_get_sell_order(
    *, public_key: str, mint: str, amount: float,
    max_slippage_bps: int, priority_fee_sol: float | None = None,
    pool_address: str | None = None,
) -> dict:
    """Build an unsigned Shrine Local Trade SELL transaction."""
    if not re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{32,44}", str(public_key or "")):
        raise LiveExecutionError("invalid_wallet_public_key")
    if not MINT_RE.fullmatch(str(mint or "")):
        raise LiveExecutionError("invalid_token_mint")
    if not 1 <= int(max_slippage_bps) <= 5000:
        raise LiveExecutionError("invalid_stored_slippage")
    try:
        quantity = Decimal(str(amount))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise LiveExecutionError("invalid_shrine_sell_amount") from exc
    if not quantity.is_finite() or quantity <= 0:
        raise LiveExecutionError("invalid_shrine_sell_amount")
    fee = float(os.getenv("SNIPER_PRIORITY_FEE_SOL", "0.000001")) if priority_fee_sol is None else float(priority_fee_sol)
    if not math.isfinite(fee) or fee < 0 or fee > 0.000001:
        raise LiveExecutionError("invalid_shrine_priority_fee")
    amount_text = format(quantity, "f")
    payload = {
        "action": "sell",
        "publicKey": public_key,
        "mint": mint,
        "amount": amount_text,
        "slippage": int(max_slippage_bps) / 100.0,
        "priorityFee": fee,
    }
    if pool_address:
        if not re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{32,44}", str(pool_address)):
            raise LiveExecutionError("invalid_shrine_pool_address")
        payload["poolAddress"] = str(pool_address)
    await _wait_for_shrine_request_slot()
    timeout = ClientTimeout(total=18, connect=5)
    async with ClientSession(timeout=timeout) as session:
        async with session.post(
            SHRINE_SOL_API_URL + "/local-trade",
            json=payload,
            headers=_shrine_headers(),
        ) as response:
            data = await response.json(content_type=None)
            if response.status == 429:
                _note_shrine_rate_limit()
            if response.status != 200 or not isinstance(data, dict) or not isinstance(data.get("tx"), str):
                provider_error = "invalid_response"
                if isinstance(data, dict):
                    provider_error = str(data.get("error") or data.get("message") or "transaction_unavailable")
                provider_error = re.sub(r"[^A-Za-z0-9_.:-]+", "_", provider_error)[:80]
                log.warning("Shrine SELL order rejected http=%s provider_error=%s", response.status, provider_error)
                # Preserve base58 case: pool addresses are case-sensitive.
                raise LiveExecutionError("shrine_order_" + provider_error)
    try:
        raw = base64.b64decode(data["tx"], validate=True)
        if not raw or len(raw) > 1_000_000:
            raise ValueError("invalid transaction length")
        unsigned = VersionedTransaction.from_bytes(raw)
        required = int(unsigned.message.header.num_required_signatures)
        signer_keys = list(unsigned.message.account_keys[:required])
        if Pubkey.from_string(public_key) not in signer_keys:
            raise LiveExecutionError("shrine_order_wallet_not_required_signer")
        if len(unsigned.signatures) != required:
            raise LiveExecutionError("shrine_transaction_signature_slots_invalid")
    except LiveExecutionError:
        raise
    except Exception as exc:
        raise LiveExecutionError("shrine_order_transaction_invalid") from exc
    return data


async def _simulate_shrine_order(order: dict) -> dict:
    """Simulate the exact unsigned Shrine transaction without signing or sending."""
    encoded = order.get("tx") if isinstance(order, dict) else None
    if not isinstance(encoded, str) or not encoded:
        raise LiveExecutionError("shrine_order_transaction_unavailable")
    result = await _solana_rpc_call(
        "simulateTransaction",
        [encoded, {
            "encoding": "base64",
            "commitment": "confirmed",
            "sigVerify": False,
            "replaceRecentBlockhash": True,
            "innerInstructions": True,
        }],
    )
    value = result.get("value") if isinstance(result, dict) else None
    if not isinstance(value, dict) or "err" not in value:
        raise LiveExecutionError("shrine_simulation_response_invalid")
    logs = value.get("logs") if isinstance(value.get("logs"), list) else []
    return {
        "ok": value.get("err") is None,
        "error": value.get("err"),
        "logs": [str(line)[:500] for line in logs[:120]],
        "unitsConsumed": value.get("unitsConsumed") if isinstance(value.get("unitsConsumed"), int) else None,
        "router": "shrine",
        "expectedOut": str(order.get("expectedOut") or order.get("amountOut") or ""),
        "minAmountOut": str(order.get("minAmountOut") or ""),
        "preBalances": value.get("preBalances") if isinstance(value.get("preBalances"), list) else None,
        "postBalances": value.get("postBalances") if isinstance(value.get("postBalances"), list) else None,
        "preTokenBalances": value.get("preTokenBalances") if isinstance(value.get("preTokenBalances"), list) else None,
        "postTokenBalances": value.get("postTokenBalances") if isinstance(value.get("postTokenBalances"), list) else None,
    }


_PUMP_CURVE_STATE_CACHE: dict[str, tuple[float, dict]] = {}
_PUMP_CURVE_STATE_CACHE_LOCK = threading.Lock()
_PUMP_CURVE_STATE_CACHE_TTL_SECONDS = 1.0
PUMP_BONDING_CURVE_DISCRIMINATOR = bytes([23, 183, 248, 55, 96, 216, 172, 96])
PUMP_PROGRAM_ID = Pubkey.from_string("6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P")
WRAPPED_SOL_MINT = "So11111111111111111111111111111111111111112"


async def _get_pump_curve_state(mint: str, *, force_refresh: bool = False) -> dict | None:
    """Read the live Pump bonding-curve reserves needed to bound safe SELL size."""
    now = time.monotonic()
    with _PUMP_CURVE_STATE_CACHE_LOCK:
        cached = _PUMP_CURVE_STATE_CACHE.get(mint)
        if not force_refresh and cached and now - cached[0] <= _PUMP_CURVE_STATE_CACHE_TTL_SECONDS:
            return dict(cached[1])
    try:
        curve, _ = Pubkey.find_program_address(
            [b"bonding-curve", bytes(Pubkey.from_string(mint))], PUMP_PROGRAM_ID
        )
        response = await _solana_rpc_call(
            "getAccountInfo",
            [str(curve), {"encoding": "base64", "commitment": "confirmed"}],
        )
        value = response.get("value") if isinstance(response, dict) else None
        if not isinstance(value, dict):
            log.info("Pump curve reserve lookup returned no account mint=%s", mint)
            return None
        if value.get("owner") != str(PUMP_PROGRAM_ID):
            log.info(
                "Pump curve reserve lookup owner mismatch mint=%s owner=%s",
                mint, str(value.get("owner") or "missing"),
            )
            return None
        account_data = value.get("data")
        if not isinstance(account_data, list) or not account_data or not isinstance(account_data[0], str):
            log.info("Pump curve reserve lookup returned unsupported data encoding mint=%s", mint)
            return None
        raw = base64.b64decode(account_data[0], validate=True)
        if len(raw) < 115 or raw[:8] != PUMP_BONDING_CURVE_DISCRIMINATOR:
            log.info(
                "Pump curve reserve lookup layout mismatch mint=%s data_len=%s discriminator=%s",
                mint, len(raw), raw[:8].hex(),
            )
            return None
        state = {
            "address": str(curve),
            "virtual_token_reserves": int.from_bytes(raw[8:16], "little"),
            "virtual_quote_reserves": int.from_bytes(raw[16:24], "little"),
            "real_token_reserves": int.from_bytes(raw[24:32], "little"),
            "real_quote_reserves": int.from_bytes(raw[32:40], "little"),
            "complete": bool(raw[48]),
            "is_mayhem_mode": bool(raw[81]),
            "is_cashback_coin": bool(raw[82]),
            "quote_mint": str(Pubkey.from_bytes(raw[83:115])),
        }
        with _PUMP_CURVE_STATE_CACHE_LOCK:
            _PUMP_CURVE_STATE_CACHE[mint] = (time.monotonic(), dict(state))
        return state
    except Exception as exc:
        log.warning("Pump curve reserve lookup inconclusive mint=%s error=%s", mint, type(exc).__name__)
        return None



async def _get_pump_curve_mayhem_status(mint: str) -> bool | None:
    """Return False for a definitively absent Pump curve, its on-chain Mayhem flag,
    or None when the RPC/account layout cannot be verified.
    """
    try:
        curve, _ = Pubkey.find_program_address(
            [b"bonding-curve", bytes(Pubkey.from_string(mint))], PUMP_PROGRAM_ID
        )
        response = await _solana_rpc_call(
            "getAccountInfo",
            [str(curve), {"encoding": "base64", "commitment": "confirmed"}],
        )
        if not isinstance(response, dict) or "value" not in response:
            return None
        value = response.get("value")
        if value is None:
            # No Pump bonding-curve PDA: this is not a Pump curve launch.
            return False
        if not isinstance(value, dict) or value.get("owner") != str(PUMP_PROGRAM_ID):
            return None
        account_data = value.get("data")
        if not isinstance(account_data, list) or not account_data or not isinstance(account_data[0], str):
            return None
        raw = base64.b64decode(account_data[0], validate=True)
        if len(raw) < 82 or raw[:8] != PUMP_BONDING_CURVE_DISCRIMINATOR:
            return None
        return bool(raw[81])
    except Exception as exc:
        log.warning("Pump Mayhem status lookup inconclusive mint=%s error=%s", mint, type(exc).__name__)
        return None


def _pump_sell_v3_min_output_lamports(order: dict) -> Decimal:
    """Read the exact minSolOutput u64 from a Pump SellV3 transaction."""
    try:
        encoded = order.get("tx") if isinstance(order, dict) else None
        if not isinstance(encoded, str):
            return Decimal("0")
        transaction = VersionedTransaction.from_bytes(base64.b64decode(encoded, validate=True))
        message = transaction.message
        for instruction in message.instructions:
            program_index = int(instruction.program_id_index)
            if program_index >= len(message.account_keys):
                continue
            if message.account_keys[program_index] != PUMP_PROGRAM_ID:
                continue
            data = bytes(instruction.data)
            if len(data) >= 24 and data[:8].hex() == "1c92de7726c469d5":
                return Decimal(int.from_bytes(data[16:24], "little"))
    except Exception:
        return Decimal("0")
    return Decimal("0")


def _is_pump_6024_simulation(simulation: dict) -> bool:
    if not isinstance(simulation, dict):
        return False
    detail = str(simulation.get("error") or "") + " " + " ".join(
        str(line) for line in simulation.get("logs", []) if line is not None
    )
    return "6024" in detail or "0x1788" in detail.lower()


async def _get_preflighted_shrine_sell_order(
    *, public_key: str, mint: str, amount: float,
    max_slippage_bps: int, priority_fee_sol: float | None = None,
    pool_address: str | None = None,
) -> tuple[dict, dict, bool]:
    """Prefer Shrine's original SellV3; add cashback-upgrade PDA only after 6024."""
    original = await _shrine_get_sell_order(
        public_key=public_key,
        mint=mint,
        amount=amount,
        max_slippage_bps=max_slippage_bps,
        priority_fee_sol=priority_fee_sol,
        pool_address=pool_address,
    )
    original_simulation = await _simulate_shrine_order(original)
    if original_simulation.get("ok") is True:
        original_simulation.setdefault("expectedOut", original.get("expectedOut") or original.get("outAmount") or "")
        log.info("Shrine SELL original transaction preflight accepted mint=%s", mint)
        return original, original_simulation, False
    if not _is_pump_6024_simulation(original_simulation):
        return original, original_simulation, False

    curve_state = await _get_pump_curve_state(mint)
    expected_out = Decimal(str(original.get("expectedOut") or original.get("outAmount") or "0"))
    min_sol_output = _pump_sell_v3_min_output_lamports(original)
    if min_sol_output > expected_out:
        expected_out = min_sol_output
    native_sol_quote = "11111111111111111111111111111111"
    supported_sol_quotes = {WRAPPED_SOL_MINT, native_sol_quote}
    if curve_state and curve_state.get("quote_mint") not in supported_sol_quotes:
        log.info(
            "Pump curve reserve check skipped non-SOL quote mint=%s quote_mint=%s",
            mint, str(curve_state.get("quote_mint") or "missing"),
        )
    if curve_state is None:
        log.info("Pump curve reserve check unavailable mint=%s; simulation remains authoritative", mint)
    if (
        curve_state
        and curve_state.get("quote_mint") in supported_sol_quotes
        and expected_out.is_finite()
        and expected_out > 0
    ):
        real_quote_reserves = Decimal(str(curve_state.get("real_quote_reserves") or "0"))
        log.warning(
            "Pump SELL reserve check mint=%s expected_out_lamports=%s min_sol_output_lamports=%s real_quote_reserves_lamports=%s quote_mint=%s cashback=%s complete=%s",
            mint, str(expected_out), str(min_sol_output), str(real_quote_reserves),
            str(curve_state.get("quote_mint")), curve_state.get("is_cashback_coin"),
            curve_state.get("complete"),
        )
        # Keep 10% of the live quote reserve as headroom. The Pump program
        # subtracts actual SOL output from real_quote_reserves; quotes near the
        # full reserve can still overflow after fees/rounding/reserve movement.
        safe_reserve_limit = real_quote_reserves * Decimal("0.90")
        if expected_out >= safe_reserve_limit:
            ratio = real_quote_reserves / expected_out if expected_out > 0 else Decimal("0")
            reserve_error = {
                "ok": False,
                "error": {"InstructionError": [3, {"Custom": 6024}]},
                "logs": ["Pump SellV3 output is too close to live real quote reserves"],
                "expectedOut": str(expected_out),
                "reserve_bound": {
                    "expected_out_lamports": str(expected_out),
                    "real_quote_reserves_lamports": str(real_quote_reserves),
                    "safe_reserve_limit_lamports": str(safe_reserve_limit),
                    "ratio": str(ratio),
                },
            }
            return original, reserve_error, False

    log.warning("Shrine SELL original transaction hit Pump 6024; retrying with v2 remaining-account tail mint=%s", mint)
    normalized = await _prepare_local_trade_order_v2_accounts(
        original, mint=mint, public_key=public_key, provider="shrine"
    )
    if normalized.get("tx") == original.get("tx"):
        return original, original_simulation, False
    normalized_simulation = await _simulate_shrine_order(normalized)
    if normalized_simulation.get("ok") is True:
        normalized_simulation.setdefault("expectedOut", normalized.get("expectedOut") or normalized.get("outAmount") or "")
        log.info("Shrine SELL normalized transaction preflight accepted mint=%s", mint)
    else:
        log.warning(
            "Shrine SELL normalized transaction still rejected mint=%s error=%s",
            mint, str(normalized_simulation.get("error"))[:240],
        )
    return normalized, normalized_simulation, True


async def simulate_shrine_sell(
    *, public_key: str, mint: str, amount: float,
    max_slippage_bps: int, priority_fee_sol: float | None = None, pool: str = "shrine",
) -> dict:
    """Get and simulate an unsigned Shrine SELL transaction; never accesses wallet secrets."""
    pool_address = pool if pool not in {"", "shrine"} else None
    _order, result, _modified = await _get_preflighted_shrine_sell_order(
        public_key=public_key, mint=mint, amount=amount,
        max_slippage_bps=max_slippage_bps, priority_fee_sol=priority_fee_sol,
        pool_address=pool_address,
    )
    result.setdefault("router", "shrine")
    return result


async def _relay_identical_signed_transaction(payload: dict, signature: str) -> bool:
    """One bounded alternate relay of the same signed bytes; never sign or rebuild."""
    global _QUICKNODE_COOLDOWN_UNTIL
    url = os.getenv("QUICKNODE_RPC_URL", "").strip()
    token = os.getenv("QUICKNODE_AUTH_TOKEN", "").strip()
    if not url.startswith("https://") or not token or time.monotonic() < _QUICKNODE_COOLDOWN_UNTIL:
        return False
    try:
        if payload.get("method") != "sendTransaction":
            return False
        transaction = VersionedTransaction.from_bytes(base64.b64decode(payload["params"][0], validate=True))
        if not transaction.signatures or str(transaction.signatures[0]) != signature:
            return False
        async with ClientSession(timeout=ClientTimeout(total=2, connect=1)) as relay_session:
            async with relay_session.post(url, json=payload, headers={"x-token": token}) as response:
                if response.status == 429:
                    retry_after = response.headers.get("Retry-After", "")
                    cooldown = _QUICKNODE_COOLDOWN_SECONDS
                    if retry_after.isdigit():
                        cooldown = max(cooldown, min(float(retry_after), 300.0))
                    _QUICKNODE_COOLDOWN_UNTIL = time.monotonic() + cooldown
                    return False
                if response.status != 200:
                    return False
                result = await response.json(content_type=None)
        accepted = isinstance(result, dict) and not result.get("error") and result.get("result") == signature
        if accepted:
            log.info("Identical signed transaction accepted by alternate RPC")
        return accepted
    except Exception as exc:
        # The first broadcast remains authoritative; an alternate RPC error
        # must never convert an accepted original into a failed order.
        log.debug("Identical transaction relay inconclusive (%s)", type(exc).__name__)
        return False


async def _broadcast_signed_transaction_via_rpc(
    signed_bytes: bytes, *, signature: str, side: str, mint: str, provider: str,
) -> dict:
    """Broadcast a locally signed transaction through our own execution RPC."""
    helius_rpc = os.getenv("HELIUS_RPC_URL", "").strip()
    quicknode_rpc = os.getenv("QUICKNODE_RPC_URL", "").strip()
    quicknode_token = os.getenv("QUICKNODE_AUTH_TOKEN", "").strip()
    alchemy_rpc = os.getenv("ALCHEMY_SOLANA_RPC_URL", "").strip()
    has_private_broadcast_rpc = (
        helius_rpc.startswith("https://")
        or (quicknode_rpc.startswith("https://") and bool(quicknode_token))
        or alchemy_rpc.startswith("https://")
    )
    if not has_private_broadcast_rpc:
        raise LiveExecutionDisabled("execution_rpc_not_configured")
    if not re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{80,100}", str(signature or "")):
        raise LiveExecutionError(provider + "_signed_signature_invalid")
    payload = {
        "jsonrpc": "2.0", "id": 1, "method": "sendTransaction",
        "params": [
            base64.b64encode(signed_bytes).decode("ascii"),
            {"encoding": "base64", "preflightCommitment": "confirmed", "maxRetries": 3},
        ],
    }
    timeout = ClientTimeout(total=20, connect=5)
    try:
        async with ClientSession(timeout=timeout) as session:
            http_status, result, _execution_provider = await _send_signed_rpc(session, payload, signature)
    except Exception as exc:
        log.warning("%s signed transaction broadcast outcome unknown mint=%s error=%s", provider, mint, type(exc).__name__)
        return {"signature": signature, "status": "unknown", "errorCode": provider + "_broadcast_outcome_unknown", "side": side, "mint": mint}

    rpc_error = result.get("error") if isinstance(result, dict) else None
    returned_signature = result.get("result") if isinstance(result, dict) else None
    if http_status == 429 or http_status >= 500:
        log.warning("%s signed transaction broadcast outcome unknown mint=%s http=%s", provider, mint, http_status)
        return {"signature": signature, "status": "unknown", "errorCode": provider + "_broadcast_http_" + str(http_status), "side": side, "mint": mint}
    if http_status != 200 or rpc_error or not isinstance(returned_signature, str):
        code = rpc_error.get("code") if isinstance(rpc_error, dict) else None
        message = rpc_error.get("message") if isinstance(rpc_error, dict) else None
        error_data = rpc_error.get("data") if isinstance(rpc_error, dict) and isinstance(rpc_error.get("data"), dict) else {}
        raw_logs = error_data.get("logs") if isinstance(error_data.get("logs"), list) else []
        safe_logs = []
        failing_program = None
        for line in raw_logs[-12:]:
            if isinstance(line, str):
                line = re.sub(r"https?://\\S+", "[url]", line)
                safe_logs.append(" ".join(line.split())[:220])
        for line in reversed(raw_logs):
            if isinstance(line, str) and " failed:" in line and line.startswith("Program "):
                failing_program = line.split(" ", 2)[1][:64]
                break
        safe_message = re.sub(r"\s+", " ", str(message or ""))[:180]
        log.warning(
            "%s sendTransaction rejected mint=%s http=%s rpc_code=%s rpc_message=%s failing_program=%s err=%r logs=%r",
            provider, mint, http_status, code, safe_message,
            failing_program or "unknown", error_data.get("err"), safe_logs,
        )
        return {"signature": signature, "status": "failed", "errorCode": provider + "_rpc_rejected_" + str(code or ("http_" + str(http_status))), "side": side, "mint": mint}
    if returned_signature != signature:
        log.warning("%s sendTransaction signature mismatch mint=%s", provider, mint)
        return {"signature": signature, "status": "unknown", "errorCode": provider + "_signature_mismatch", "side": side, "mint": mint}

    for attempt in range(4):
        try:
            status = await fetch_signature_status(signature)
            classification = classify_signature_status(status)
            if classification == "failed":
                return {"signature": signature, "status": "failed", "errorCode": "confirmed_sell_chain_failure" if side == "sell" else provider + "_onchain_failed", "slot": (status or {}).get("slot"), "side": side, "mint": mint}
            if classification == "confirmed":
                return {"signature": signature, "status": "confirmed", "slot": status.get("slot"), "side": side, "mint": mint}
            if attempt == 1 and status is None:
                await _relay_identical_signed_transaction(payload, signature)
        except Exception as exc:
            log.warning("%s signature confirmation lookup inconclusive mint=%s error=%s", provider, mint, type(exc).__name__)
        if attempt < 3:
            await asyncio.sleep(1.0)
    return {"signature": signature, "status": "unknown", "errorCode": provider + "_confirmation_timeout", "side": side, "mint": mint}


def _shrine_buy_simulation_safe(
    simulation: dict, order: dict, *, public_key: str, mint: str,
    amount: float, priority_fee_sol: float | None,
) -> bool:
    """Require successful simulation, positive wallet token delta and bounded SOL debit."""
    if not isinstance(simulation, dict) or simulation.get("ok") is not True:
        return False
    try:
        raw_tx = base64.b64decode(order.get("tx"), validate=True)
        transaction = VersionedTransaction.from_bytes(raw_tx)
        account_keys = [str(key) for key in transaction.message.account_keys]
        wallet_index = account_keys.index(public_key)
        pre = simulation.get("preBalances")
        post = simulation.get("postBalances")
        if (not isinstance(pre, list) or not isinstance(post, list)
                or wallet_index >= len(pre) or wallet_index >= len(post)
                or type(pre[wallet_index]) is not int or type(post[wallet_index]) is not int):
            return False
        debit = pre[wallet_index] - post[wallet_index]
        pre_tokens = simulation.get("preTokenBalances") or []
        post_tokens = simulation.get("postTokenBalances") or []
        def token_raw(rows):
            total = 0
            for item in rows:
                if not isinstance(item, dict) or item.get("mint") != mint or item.get("owner") != public_key:
                    continue
                amount_data = item.get("uiTokenAmount")
                raw_amount = amount_data.get("amount") if isinstance(amount_data, dict) else None
                if not isinstance(raw_amount, str) or not raw_amount.isdigit():
                    return None
                total += int(raw_amount)
            return total
        before = token_raw(pre_tokens)
        after = token_raw(post_tokens)
        if before is None or after is None or after <= before:
            return False
        requested = int(Decimal(str(amount)) * Decimal(1_000_000_000))
        fee = int(Decimal(str(priority_fee_sol or 0)) * Decimal(1_000_000_000))
        # The canonical BUY wallet reserve allows at most 0.003 SOL of recoverable
        # account rent/overhead in addition to the requested SOL and network fee.
        maximum_debit = requested + fee + 3_000_000 + 100_000
        return debit > 0 and debit <= maximum_debit
    except Exception:
        return False


async def _within_pre_launch_deadline(operation, deadline):
    """Bound only pre-relay work; never cancel an in-flight broadcast."""
    if deadline is None:
        return await operation()
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise LiveExecutionError("pre_launch_build_deadline_expired")
    try:
        return await asyncio.wait_for(operation(), timeout=remaining)
    except asyncio.TimeoutError as exc:
        raise LiveExecutionError("pre_launch_build_deadline_expired") from exc
    except (ClientError, ValueError) as exc:
        # The operation is explicitly pre-relay. A network/JSON rejection
        # cannot be an unknown chain outcome and must not occupy a slot.
        raise LiveExecutionError("pre_launch_builder_unavailable") from exc


async def execute_shrine_local_trade(
    *,
    public_key: str,
    secret_key_base58: str,
    mint: str,
    side: str,
    amount: float,
    max_slippage_bps: int,
    priority_fee_sol: float | None = None,
    pool: str = "shrine",
    before_broadcast=None,
    pump_fallback_deadline: float | None = None,
) -> dict:
    """Build, simulate, locally sign and broadcast a Shrine BUY or SELL."""
    if not live_execution_enabled():
        raise LiveExecutionDisabled("live_execution_globally_disabled")
    if side not in {"buy", "sell"}:
        raise LiveExecutionDisabled("shrine_trade_side_unsupported")
    try:
        keypair = Keypair.from_base58_string(secret_key_base58)
    except Exception as exc:
        raise LiveExecutionError("wallet_secret_invalid") from exc
    if str(keypair.pubkey()) != public_key:
        raise LiveExecutionError("wallet_key_mismatch")

    if side == "buy":
        order = await _within_pre_launch_deadline(lambda: _shrine_get_buy_order(
            public_key=public_key, mint=mint, amount=amount,
            max_slippage_bps=max_slippage_bps, priority_fee_sol=priority_fee_sol,
        ), pump_fallback_deadline)
        simulation = await _within_pre_launch_deadline(
            lambda: _simulate_shrine_order(order), pump_fallback_deadline
        )
        if not _shrine_buy_simulation_safe(
            simulation, order, public_key=public_key, mint=mint,
            amount=amount, priority_fee_sol=priority_fee_sol,
        ):
            # Keep actionable simulation diagnostics while excluding transaction
            # bytes, API credentials, wallet secrets and provider URLs.
            safe_error = simulation.get("error") if isinstance(simulation, dict) else None
            try:
                safe_error = json.dumps(safe_error, sort_keys=True, separators=(",", ":"))[:400]
            except Exception:
                safe_error = type(safe_error).__name__
            raw_logs = simulation.get("logs") if isinstance(simulation, dict) else []
            safe_logs = [
                re.sub(r"https?://\\S+", "[url]", re.sub(r"\\s+", " ", str(line)))[:280]
                for line in (raw_logs[:12] if isinstance(raw_logs, list) else [])
                if line is not None
            ]
            log.warning(
                "Shrine BUY unsigned simulation rejected mint=%s error=%s logs=%s units_consumed=%s "
                "expected_out=%s min_out=%s",
                mint, safe_error, safe_logs,
                simulation.get("unitsConsumed") if isinstance(simulation, dict) else None,
                str(order.get("expectedOut") or order.get("amountOut") or "")[:40],
                str(order.get("minAmountOut") or "")[:40],
            )
            raise LiveExecutionError("shrine_buy_preflight_failed")
    else:
        pool_address = pool.split(":", 1)[1] if pool.startswith("shrine:") else None
        order, simulation, _modified = await _get_preflighted_shrine_sell_order(
            public_key=public_key, mint=mint, amount=amount,
            max_slippage_bps=max_slippage_bps, priority_fee_sol=priority_fee_sol,
            pool_address=pool_address,
        )
        if simulation.get("ok") is not True:
            log.warning("Shrine SELL unsigned simulation rejected mint=%s", mint)
            raise LiveExecutionError("shrine_sell_preflight_failed")

    signed_bytes = _sign_versioned_transaction(str(order["tx"]), keypair, "shrine")
    signed_transaction = VersionedTransaction.from_bytes(signed_bytes)
    required = int(signed_transaction.message.header.num_required_signatures)
    signer_keys = list(signed_transaction.message.account_keys[:required])
    try:
        signer_index = signer_keys.index(keypair.pubkey())
    except ValueError as exc:
        raise LiveExecutionError("shrine_order_wallet_not_required_signer") from exc
    signature = str(signed_transaction.signatures[signer_index])
    if not re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{80,100}", signature):
        raise LiveExecutionError("shrine_signed_signature_invalid")

    if signer_index != 0 or any(item == Signature.default() for item in signed_transaction.signatures):
        raise LiveExecutionError("shrine_transaction_required_signatures_incomplete")
    if side == "buy" and pump_fallback_deadline is not None:
        # A Pump fallback must satisfy BOTH the existing Shrine simulation
        # and the original mandatory Pump net-cost guard, before reserving.
        if not callable(before_broadcast):
            raise LiveExecutionError("pre_launch_fallback_reservation_required")
        rpc_url = os.getenv("HELIUS_RPC_URL", "").strip()
        if not rpc_url.startswith("https://"):
            raise LiveExecutionDisabled("helius_execution_rpc_not_configured")
        async with ClientSession(timeout=ClientTimeout(total=6, connect=3)) as session:
            await _within_pre_launch_deadline(
                lambda: _guard_pump_buy_cost(
                    session, rpc_url, signed_bytes, public_key=public_key,
                    mint=mint, amount=amount, max_slippage_bps=max_slippage_bps,
                ), pump_fallback_deadline,
            )
        if time.monotonic() >= pump_fallback_deadline:
            raise LiveExecutionError("pre_launch_build_deadline_expired")
    if side == "buy" and callable(before_broadcast):
        await before_broadcast(signature, order.get("lastValidBlockHeight"), "shrine")
    result = await _broadcast_signed_transaction_via_rpc(
        signed_bytes, signature=signature, side=side, mint=mint, provider="shrine",
    )
    if result.get("status") == "confirmed":
        result["outputAmount"] = str(order.get("expectedOut") or "")
        result["router"] = "shrine"
        if side == "buy":
            result["executionRoute"] = "shrine"
    return result


async def simulate_pumpportal_sell(
    *, public_key: str, mint: str, amount: float,
    max_slippage_bps: int, priority_fee_sol: float | None = None, pool: str = "auto",
) -> dict:
    """Build and simulate a SELL without retrieving secrets, signing, or broadcasting."""
    if not re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{32,44}", str(public_key or "")):
        raise ValueError("invalid_wallet_public_key")
    fee = priority_fee_sol
    if fee is None:
        fee = float(os.getenv("SNIPER_PRIORITY_FEE_SOL", "0.000001"))
    trade_request = build_pumpportal_trade_request(
        public_key=public_key, mint=mint, side="sell", amount=amount,
        max_slippage_bps=max_slippage_bps, priority_fee_sol=fee, pool=pool,
    )
    timeout = ClientTimeout(total=18, connect=4)
    async with ClientSession(timeout=timeout) as session:
        unsigned_bytes = await _build_unsigned_pumpportal_transaction(
            session, trade_request, Pubkey.from_string(public_key)
        )
    encoded = base64.b64encode(unsigned_bytes).decode("ascii")
    result = await _solana_rpc_call(
        "simulateTransaction",
        [encoded, {
            "encoding": "base64", "commitment": "confirmed",
            "sigVerify": False, "replaceRecentBlockhash": True,
            "innerInstructions": True,
        }],
    )
    value = result.get("value") if isinstance(result, dict) else None
    if not isinstance(value, dict) or "err" not in value:
        raise LiveExecutionError("pumpportal_simulation_response_invalid")
    logs = value.get("logs") if isinstance(value.get("logs"), list) else []
    return {
        "ok": value.get("err") is None,
        "error": value.get("err"),
        "logs": [str(line)[:500] for line in logs[:120]],
        "unitsConsumed": value.get("unitsConsumed") if isinstance(value.get("unitsConsumed"), int) else None,
        "returnData": value.get("returnData") if isinstance(value.get("returnData"), dict) else None,
    }


def _pump_buy_cost_cap_lamports(amount: float, max_slippage_bps: int) -> int:
    requested = int(Decimal(str(amount)) * Decimal(1_000_000_000))
    # Allow configured slippage (up to 5% with a small buffer) and 20k
    # lamports of fees. Only rent verified from same-transaction account state is exempt.
    tolerance_bps = min(500, max_slippage_bps + 100)
    return requested + requested * tolerance_bps // 10_000 + 20_000


def _verified_new_pump_program_account_rent_lamports(
    pre_balances: Any, post_balances: Any, post_accounts: Any,
    account_keys: list[str], minimum_rent_by_data_length: dict[int, int],
) -> int:
    """Sum only rent-exempt minimums for newly-created Pump-owned accounts."""
    if (not isinstance(pre_balances, list) or not isinstance(post_balances, list)
            or not isinstance(post_accounts, list)
            or len(pre_balances) != len(post_balances)
            or len(post_accounts) != len(account_keys)
            or len(account_keys) != len(pre_balances)):
        return 0
    verified = 0
    for index, account in enumerate(post_accounts):
        if (pre_balances[index] != 0 or post_balances[index] <= 0
                or not isinstance(account, dict)
                or account.get("owner") != str(PUMP_PROGRAM_ID)):
            continue
        data = account.get("data")
        if (not isinstance(data, list) or len(data) < 2
                or data[1] != "base64" or not isinstance(data[0], str)):
            continue
        try:
            raw = base64.b64decode(data[0], validate=True)
        except Exception:
            continue
        if not raw:
            continue
        minimum_rent = minimum_rent_by_data_length.get(len(raw))
        lamports = account.get("lamports")
        if (isinstance(minimum_rent, int) and not isinstance(minimum_rent, bool)
                and minimum_rent > 0 and type(lamports) is int
                and lamports >= minimum_rent):
            verified += minimum_rent
    return verified


async def _pump_new_program_account_rent(value: dict, account_keys: list[str]) -> int:
    """Verify rent for new Pump-owned PDAs using post-simulation account state."""
    pre = value.get("preBalances")
    post = value.get("postBalances")
    accounts = value.get("accounts")
    if (not isinstance(pre, list) or not isinstance(post, list)
            or not isinstance(accounts, list) or len(accounts) != len(account_keys)
            or len(pre) != len(account_keys) or len(post) != len(account_keys)):
        return 0
    lengths = set()
    for index, account in enumerate(accounts):
        if (pre[index] == 0 and post[index] > 0 and isinstance(account, dict)
                and account.get("owner") == str(PUMP_PROGRAM_ID)):
            data = account.get("data")
            if isinstance(data, list) and len(data) >= 2 and data[1] == "base64" and isinstance(data[0], str):
                try:
                    raw = base64.b64decode(data[0], validate=True)
                    if raw:
                        lengths.add(len(raw))
                except Exception:
                    pass
    minimums = {}
    for length in lengths:
        result = await _solana_rpc_call("getMinimumBalanceForRentExemption", [length])
        if isinstance(result, int) and not isinstance(result, bool):
            minimums[length] = result
    return _verified_new_pump_program_account_rent_lamports(
        pre, post, accounts, account_keys, minimums,
    )

def _pump_buy_simulated_cost_components(value: dict, wallet: str, mint: str, *,
                                        verified_program_rent_lamports: int = 0) -> tuple[int, int, int]:
    """Return (net spend excluding verified rent, verified rent, gross wallet debit).

    PumpPortal transactions can create more than the bought token's ATA. Only
    newly-created, wallet-owned SPL/Token-2022 accounts are treated as
    recoverable rent; deposits to existing or third-party accounts are spend.
    """
    pre, post = value.get("preBalances"), value.get("postBalances")
    if (not isinstance(pre, list) or not isinstance(post, list)
            or not pre or len(pre) != len(post)
            or any(type(x) is not int or x < 0 for x in pre + post)):
        raise LiveExecutionError("pump_buy_simulation_balances_unavailable")
    pre_tokens, post_tokens = value.get("preTokenBalances"), value.get("postTokenBalances")
    if not isinstance(pre_tokens, list) or not isinstance(post_tokens, list):
        raise LiveExecutionError("pump_buy_simulation_balances_unavailable")

    def owned_tokens(rows):
        owned = {}
        for row in rows:
            if not isinstance(row, dict):
                raise LiveExecutionError("pump_buy_simulation_balances_unavailable")
            if row.get("owner") != wallet:
                continue
            index = row.get("accountIndex")
            token_mint = row.get("mint")
            amount = (row.get("uiTokenAmount") or {}).get("amount")
            if (type(index) is not int or not 0 < index < len(pre) or index in owned
                    or not isinstance(token_mint, str) or not MINT_RE.fullmatch(token_mint)
                    or not isinstance(amount, str) or not amount.isdigit()
                    or row.get("programId") not in (SPL_TOKEN_PROGRAM_ID, TOKEN_2022_PROGRAM_ID)):
                raise LiveExecutionError("pump_buy_simulation_balances_unavailable")
            owned[index] = (token_mint, int(amount))
        return owned

    before, after = owned_tokens(pre_tokens), owned_tokens(post_tokens)
    target_before = sum(amount for token_mint, amount in before.values() if token_mint == mint)
    target_after = sum(amount for token_mint, amount in after.values() if token_mint == mint)
    if target_after <= target_before:
        raise LiveExecutionError("pump_buy_simulation_token_delivery_missing")

    # Count rent only for wallet-owned token accounts created by this tx:
    # absent from preTokenBalances and funded from a zero-lamport account.
    rent = sum(
        max(0, post[index] - pre[index])
        for index in after
        if index not in before and pre[index] == 0
    )
    if (type(verified_program_rent_lamports) is not int
            or isinstance(verified_program_rent_lamports, bool)
            or verified_program_rent_lamports < 0):
        raise LiveExecutionError("pump_buy_simulation_balances_unavailable")
    rent += verified_program_rent_lamports
    gross_debit = pre[0] - post[0]
    cost = gross_debit - rent
    if cost <= 0:
        raise LiveExecutionError("pump_buy_simulation_balances_unavailable")
    return cost, rent, gross_debit


def _pump_buy_simulated_cost(value: dict, wallet: str, mint: str) -> int:
    """Read exact same-transaction balance deltas, never a moving wallet snapshot."""
    return _pump_buy_simulated_cost_components(value, wallet, mint)[0]


async def _guard_pump_buy_cost(session, rpc_url: str, signed_bytes: bytes, *,
                              public_key: str, mint: str, amount: float,
                              max_slippage_bps: int) -> None:
    """Reject verified excessive BUY costs before relay; preserve old RPC compatibility."""
    async def simulate():
        transaction = VersionedTransaction.from_bytes(signed_bytes)
        message = transaction.message
        if isinstance(message, MessageV0):
            resolved_keys = await _resolve_message_v0_account_keys(message)
        else:
            resolved_keys = list(message.account_keys)
        account_addresses = [str(key) for key in resolved_keys]
        # Request post-simulation states for the transaction's accounts. This
        # lets us identify new Pump-owned PDAs funded by the wallet without
        # exempting arbitrary transfers or deposits to existing accounts.
        request_accounts = (
            {"encoding": "base64", "addresses": account_addresses}
            if 0 < len(account_addresses) <= 100 else None
        )
        config = {
            "encoding": "base64", "commitment": "confirmed",
            "sigVerify": False, "replaceRecentBlockhash": False,
        }
        if request_accounts is not None:
            config["accounts"] = request_accounts
        payload = {
            "jsonrpc": "2.0", "id": 1, "method": "simulateTransaction",
            "params": [base64.b64encode(_simulation_only_bytes(signed_bytes)).decode("ascii"), config],
        }
        result = await _simulate_signed_rpc(session, payload, rpc_url)
        if not isinstance(result, dict) or result.get("error"):
            raise LiveExecutionError("pump_buy_cost_check_unavailable")
        value = (result.get("result") or {}).get("value")
        if not isinstance(value, dict) or "err" not in value:
            raise LiveExecutionError("pump_buy_cost_check_unavailable")
        if value["err"] is not None:
            # Preserve the fail-closed behavior, but retain enough sanitized
            # simulation evidence to identify the actual Pump/Solana failure.
            sim_logs = value.get("logs") if isinstance(value.get("logs"), list) else []
            safe_logs = [
                re.sub(r"\s+", " ", str(line))[:350]
                for line in sim_logs[:12]
                if line is not None
            ]
            try:
                sim_error = json.dumps(value["err"], sort_keys=True, separators=(",", ":"))[:500]
            except Exception:
                sim_error = type(value["err"]).__name__
            log.warning(
                "Live BUY cost simulation rejected mint=%s error=%s logs=%s units_consumed=%s",
                mint, sim_error, safe_logs,
                value.get("unitsConsumed") if isinstance(value.get("unitsConsumed"), int) else None,
            )
            try:
                sim_error_text = json.dumps(value["err"], sort_keys=True, separators=(",", ":"))
            except Exception:
                sim_error_text = str(value["err"])
            blockhash_not_found = (
                "BlockhashNotFound" in sim_error_text
                or any(isinstance(line, str) and "BlockhashNotFound" in line for line in sim_logs)
            )
            if blockhash_not_found:
                raise LiveExecutionError("pump_buy_blockhash_not_found")
            too_much_sol_required = any(
                isinstance(line, str) and (
                    "Error Number: 6002" in line
                    or "custom program error: 0x1772" in line.lower()
                    or "TooMuchSolRequired" in line
                )
                for line in sim_logs
            )
            if too_much_sol_required:
                raise LiveExecutionError("pump_buy_cost_simulation_rejected_6002")
            raise LiveExecutionError("pump_buy_cost_simulation_rejected")
        value["_pump_simulation_account_keys"] = account_addresses if request_accounts is not None else []
        return value

    started = time.perf_counter()
    try:
        value = await asyncio.wait_for(simulate(), timeout=5.5)
        account_keys = value.get("_pump_simulation_account_keys")
        program_rent = (
            await _pump_new_program_account_rent(value, account_keys)
            if isinstance(account_keys, list) and account_keys else 0
        )
        cost, rent, gross_debit = _pump_buy_simulated_cost_components(
            value, public_key, mint, verified_program_rent_lamports=program_rent,
        )
    except LiveExecutionError as exc:
        # Cost simulation is a mandatory last-mile BUY guard. If the RPC cannot
        # return complete wallet/token balances, fail closed before relay.
        if str(exc) in {"pump_buy_simulation_balances_unavailable", "pump_buy_cost_check_unavailable"}:
            raise LiveExecutionError("pump_buy_cost_check_unavailable") from exc
        raise
    except Exception as exc:
        raise LiveExecutionError("pump_buy_cost_check_unavailable") from exc
    cap = _pump_buy_cost_cap_lamports(amount, max_slippage_bps)
    log.info(
        "Live BUY cost check mint=%s net_cost_lamports=%d verified_account_rent_lamports=%d "
        "gross_debit_lamports=%d cap_lamports=%d elapsed_ms=%.1f",
        mint, cost, rent, gross_debit, cap, (time.perf_counter() - started) * 1000,
    )
    # The configured trade cap applies to swap spend plus fees. Verified rent
    # for newly-created wallet-owned accounts is allowed on top of that cap.
    # Unverified transfers/deposits remain included in net spend.
    if cost > cap:
        raise LiveExecutionError("pump_buy_cost_over_cap")


def _jupiter_buy_error_allows_pumpportal_fallback(error_code: str) -> bool:
    """Allow only failures proven to occur before signing/broadcast; never retry an ambiguous BUY."""
    code = str(error_code or "")
    if code == "jupiter_dex_reverse_quote_unavailable":
        return True  # Quote/preflight only; no BUY transaction has been signed or sent.
    allowed_suffixes = {
        "no_route",
        "token_not_tradable",
        "insufficient_liquidity",
        "unsupported_token",
    }
    match = re.fullmatch(r"jupiter_order_http_(400|404)_([a-z0-9_]+)", code)
    # A generic HTTP 400 from /order is a pre-transaction provider rejection.
    # Do not extend this to 429/5xx, slippage, fee, price, simulation or execute errors.
    return bool(match and (
        match.group(2) in allowed_suffixes
        or (match.group(1) == "400" and match.group(2) == "provider_rejected")
    ))


async def execute_pumpportal_local_trade(
    *,
    public_key: str,
    secret_key_base58: str,
    mint: str,
    side: str,
    amount: float,
    max_slippage_bps: int,
    priority_fee_sol: float | None = None,
    pool: str = "auto",
    entry_reference_price_sol=None,
    require_reference_price: bool = True,
    required_quote_mint: str | None = None,
    before_broadcast=None,
    pre_launch_entry: bool = False,
    pre_launch_deadline: float | None = None,
    verified_token_decimals: int | None = None,
) -> dict:
    """Build, locally sign and broadcast one trade, then confirm it."""
    jupiter_requested = side == "buy" and pool in {"jupiter", "zombcash_direct"}

    async def reserve_jupiter_buy(signature, last_valid_block_height):
        await before_broadcast(signature, last_valid_block_height, "jupiter")

    if jupiter_requested:
        # Jupiter is the primary BUY route for non-First-Launch strategies and
        # the direct ZOMBCASH cycle. PumpPortal is a fallback ONLY when Jupiter
        # explicitly reports that no usable route/token route exists before
        # signing or broadcast. Price, fee, slippage, simulation, and unknown
        # execution outcomes must never trigger a second BUY via fallback.
        direct_zombcash = pool == "zombcash_direct"
        try:
            jupiter_result = await execute_jupiter_local_trade(
                public_key=public_key, secret_key_base58=secret_key_base58, mint=mint, side=side,
                amount=amount, max_slippage_bps=max_slippage_bps, priority_fee_sol=priority_fee_sol,
                pool="jupiter", entry_reference_price_sol=entry_reference_price_sol,
                require_reference_price=require_reference_price,
                required_quote_mint=required_quote_mint,
                before_broadcast=reserve_jupiter_buy if before_broadcast is not None else None,
            )
            if isinstance(jupiter_result, dict):
                jupiter_result["executionRoute"] = "jupiter"
            return jupiter_result
        except LiveExecutionError as exc:
            code = str(exc)
            if required_quote_mint is not None or not _jupiter_buy_error_allows_pumpportal_fallback(code):
                raise
            log.warning(
                "Jupiter BUY has no route; using PumpPortal fallback mint=%s reason=%s",
                mint, code,
            )
            pool = "auto" if direct_zombcash else "pump"
    if side == "buy":
        if pool == "zombcash_direct":
            raise LiveExecutionDisabled("live_buy_route_not_verified")
        elif pool in {"auto", "pump"}:
            pool = "pump"
        else:
            raise LiveExecutionDisabled("live_buy_route_not_verified")
    if side == "sell" and (pool == "shrine" or pool.startswith("shrine:")):
        shrine_result = await execute_shrine_local_trade(
            public_key=public_key,
            secret_key_base58=secret_key_base58,
            mint=mint,
            side=side,
            amount=amount,
            max_slippage_bps=max_slippage_bps,
            priority_fee_sol=priority_fee_sol,
            pool=pool,
        )
        # Only a definitive RPC preflight rejection proves the Shrine
        # transaction was not relayed. Unknown outcomes must never fail over.
        if (
            isinstance(shrine_result, dict)
            and shrine_result.get("status") == "failed"
            and shrine_result.get("errorCode") == "shrine_rpc_rejected_-32002"
        ):
            log.warning(
                "Shrine SELL rejected by RPC preflight; trying freshly simulated Jupiter route mint=%s",
                mint,
            )
            try:
                return await execute_jupiter_local_trade(
                    public_key=public_key,
                    secret_key_base58=secret_key_base58,
                    mint=mint,
                    side=side,
                    amount=amount,
                    max_slippage_bps=max_slippage_bps,
                    priority_fee_sol=priority_fee_sol,
                    pool="jupiter",
                    verified_token_decimals=verified_token_decimals,
                )
            except LiveExecutionError as exc:
                if str(exc) != "jupiter_sell_preflight_failed":
                    raise
                # The fallback was rejected before signing; the earlier Shrine
                # transaction did have a signature. Do not accidentally record
                # this whole order as an unsigned failure eligible for fast retry.
                log.warning("Shrine SELL fallback rejected before signing mint=%s; preserving prior signature", mint)
                return shrine_result
        return shrine_result

    if side == "sell" and pool == "jupiter":
        return await execute_jupiter_local_trade(
            public_key=public_key,
            secret_key_base58=secret_key_base58,
            mint=mint,
            side=side,
            amount=amount,
            max_slippage_bps=max_slippage_bps,
            priority_fee_sol=priority_fee_sol,
            pool=pool,
            verified_token_decimals=verified_token_decimals,
        )


    if not live_execution_enabled():
        raise LiveExecutionDisabled("live_execution_globally_disabled")

    execution_started = time.perf_counter()
    # Helius is an execution RPC only: it is never opened by launch discovery or paper mode.
    rpc_url = os.getenv("HELIUS_RPC_URL", "").strip()
    if not rpc_url.startswith("https://"):
        raise LiveExecutionDisabled("helius_execution_rpc_not_configured")

    try:
        keypair = Keypair.from_base58_string(secret_key_base58)
    except Exception as exc:
        raise LiveExecutionError("wallet_secret_invalid") from exc
    if str(keypair.pubkey()) != public_key:
        raise LiveExecutionError("wallet_key_mismatch")

    fee = priority_fee_sol
    if fee is None:
        fee = float(os.getenv("SNIPER_PRIORITY_FEE_SOL", "0.000001"))
    trade_request = build_pumpportal_trade_request(
        public_key=public_key,
        mint=mint,
        side=side,
        amount=amount,
        max_slippage_bps=max_slippage_bps,
        priority_fee_sol=fee,
        pool=pool,
    )

    timeout = ClientTimeout(total=12, connect=4)
    async with ClientSession(timeout=timeout) as session:
        async def build_transaction(request):
            return await _within_pre_launch_deadline(
                lambda: _build_signed_pumpportal_transaction(session, request, keypair),
                pre_launch_deadline if pre_launch_entry and side == "buy" else None,
            )

        try:
            signed_bytes = await build_transaction(trade_request)
        except LiveExecutionError as exc:
            # A just-created Pump curve may not be indexed by PumpPortal yet.
            # Retry only while the request is still unsigned and only for
            # Pre-Launch BUY HTTP 400. These bounded retries cannot duplicate a
            # transaction because signing/reservation/broadcast have not begun.
            error_code = str(exc)
            if pre_launch_entry and side == "buy" and error_code == "pumpportal_http_400":
                retry_code = error_code
                recovered = False
                for retry_number, delay_seconds in enumerate((0.25, 0.5), start=1):
                    log.warning(
                        "Pre-Launch PumpPortal BUY builder returned HTTP 400; retrying unsigned build "
                        "attempt=%s/2 delay_ms=%s mint=%s pool=%s",
                        retry_number, int(delay_seconds * 1000),
                        str(mint)[:48], str(pool)[:24],
                    )
                    await asyncio.sleep(delay_seconds)
                    try:
                        signed_bytes = await build_transaction(trade_request)
                    except LiveExecutionError as retry_exc:
                        retry_code = str(retry_exc)
                        log.warning(
                            "Pre-Launch PumpPortal BUY builder retry failed attempt=%s/2 error_code=%s mint=%s",
                            retry_number, retry_code[:80], str(mint)[:48],
                        )
                        # A non-400 error is not assumed transient. Do not spend
                        # more requests on an unsupported/invalid build.
                        if retry_code != "pumpportal_http_400":
                            break
                        # Live native-SOL Pre-Launch supplies a verified
                        # candidate deadline and durable reservation callback.
                        # After one repeat 400, try the independent existing
                        # Shrine builder instead of hammering the same edge.
                        # No fallback is possible after reserving/broadcasting.
                        if (retry_number == 1 and pre_launch_deadline is not None
                                and callable(before_broadcast) and not jupiter_requested
                                and trade_request.get("pool") == "pump"
                                and required_quote_mint is None):
                            fallback_deadline = min(pre_launch_deadline, time.monotonic() + 6.0)
                            if fallback_deadline <= time.monotonic():
                                raise LiveExecutionError("pre_launch_build_deadline_expired")
                            log.warning(
                                "Pre-Launch PumpPortal repeated HTTP 400; trying bounded Shrine BUY mint=%s",
                                str(mint)[:48],
                            )
                            return await execute_shrine_local_trade(
                                public_key=public_key, secret_key_base58=secret_key_base58,
                                mint=mint, side=side, amount=amount,
                                max_slippage_bps=max_slippage_bps, priority_fee_sol=fee,
                                pool="shrine", before_broadcast=before_broadcast,
                                pump_fallback_deadline=fallback_deadline,
                            )
                    else:
                        recovered = True
                        log.info(
                            "Pre-Launch PumpPortal BUY builder recovered after HTTP 400 retry attempt=%s mint=%s",
                            retry_number, str(mint)[:48],
                        )
                        break
                # A freshly-created Pump token can graduate from its bonding
                # curve to PumpSwap before the 30-second CREATE window closes.
                # PumpPortal documents "pump-amm" for that migrated pool. Try it
                # only after the normal pump route has failed all bounded unsigned
                # retries; no signature reservation or broadcast has happened yet.
                if (not recovered and retry_code == "pumpportal_http_400"
                        and trade_request.get("pool") == "pump"):
                    fallback_request = {**trade_request, "pool": "pump-amm"}
                    log.warning(
                        "Pre-Launch PumpPortal BUY trying documented PumpSwap fallback after HTTP 400 mint=%s",
                        str(mint)[:48],
                    )
                    try:
                        signed_bytes = await build_transaction(fallback_request)
                    except LiveExecutionError as fallback_exc:
                        retry_code = str(fallback_exc)
                        log.warning(
                            "Pre-Launch PumpPortal PumpSwap fallback failed error_code=%s mint=%s",
                            retry_code[:80], str(mint)[:48],
                        )
                        # The CREATE feed can contain a valid launch that is
                        # not indexed under the expected Pump route yet. As a
                        # final unsigned-only fallback, let PumpPortal choose
                        # among its documented pools; this runs only after the
                        # explicit Pump and PumpSwap attempts have failed.
                        if retry_code == "pumpportal_http_400":
                            auto_request = {**trade_request, "pool": "auto"}
                            log.warning(
                                "Pre-Launch PumpPortal BUY trying documented auto-pool fallback mint=%s",
                                str(mint)[:48],
                            )
                            try:
                                signed_bytes = await build_transaction(auto_request)
                            except LiveExecutionError as auto_exc:
                                retry_code = str(auto_exc)
                                log.warning(
                                    "Pre-Launch PumpPortal auto-pool fallback failed error_code=%s mint=%s",
                                    retry_code[:80], str(mint)[:48],
                                )
                            else:
                                trade_request = auto_request
                                recovered = True
                                log.info(
                                    "Pre-Launch PumpPortal BUY recovered via auto-pool fallback mint=%s",
                                    str(mint)[:48],
                                )
                    else:
                        trade_request = fallback_request
                        recovered = True
                        log.info(
                            "Pre-Launch PumpPortal BUY recovered via PumpSwap fallback mint=%s",
                            str(mint)[:48],
                        )
                if recovered:
                    error_code = ""
                elif retry_code.startswith("pumpportal_http_"):
                    raise LiveExecutionError(
                        "buy_prebroadcast_" + retry_code + "_retry_exhausted"
                    ) from exc
                elif retry_code.startswith("pumpportal_"):
                    raise LiveExecutionError("buy_prebroadcast_build_failed") from exc
                else:
                    raise LiveExecutionError(retry_code or "pumpportal_transaction_build_failed") from exc
            if error_code:
                # This is the initial builder, before any sendTransaction call.
                # Never use this marker in the post-send/rebuild branch.
                if side == "buy" and error_code.startswith("pumpportal_http_"):
                    raise LiveExecutionError("buy_prebroadcast_" + error_code) from exc
                if side == "buy" and error_code.startswith("pumpportal_"):
                    raise LiveExecutionError("buy_prebroadcast_build_failed") from exc
                raise
        if side == "buy":
            async def verify_buy_cost(transaction_bytes):
                await _within_pre_launch_deadline(
                    lambda: _guard_pump_buy_cost(
                        session, rpc_url, transaction_bytes, public_key=public_key,
                        mint=mint, amount=amount, max_slippage_bps=max_slippage_bps,
                    ),
                    pre_launch_deadline if pre_launch_entry else None,
                )
            try:
                await verify_buy_cost(signed_bytes)
            except LiveExecutionError as exc:
                if str(exc) == "pump_buy_blockhash_not_found":
                    # Still before before_broadcast/signature reservation and sendTransaction:
                    # refresh exactly once, re-sign, then rerun the full cost simulation.
                    log.warning("Pump BUY simulation found BlockhashNotFound; refreshing once before signature reservation mint=%s", mint)
                    signed_bytes = await _refresh_pump_buy_blockhash(signed_bytes, keypair)
                    await verify_buy_cost(signed_bytes)
                elif str(exc) == "pump_buy_cost_simulation_rejected_6002":
                    # A definitive Pump TooMuchSolRequired result from the local
                    # simulation means the unsigned quote is stale. Rebuild once
                    # from PumpPortal at the same configured slippage, then run the
                    # mandatory cost simulation again before any broadcast.
                    log.warning(
                        "Pump BUY cost simulation rejected stale quote (6002); rebuilding once at unchanged slippage mint=%s",
                        mint,
                    )
                    signed_bytes = await build_transaction(trade_request)
                    await verify_buy_cost(signed_bytes)
                else:
                    raise
        prepare_signed_ms = (time.perf_counter() - execution_started) * 1000
        log.info(
            "Live execution phase=prepare_signed side=%s mint=%s elapsed_ms=%.1f",
            side, mint, prepare_signed_ms,
        )
        # Keep the transaction signature even when the broadcast RPC times out.
        signed_transaction = VersionedTransaction.from_bytes(signed_bytes)
        local_signature = str(signed_transaction.signatures[0]) if signed_transaction.signatures else None
        if not local_signature or not re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{80,100}", local_signature):
            raise LiveExecutionError("signed_transaction_signature_missing")
        encoded = base64.b64encode(signed_bytes).decode("ascii")
        rpc_payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "sendTransaction",
            "params": [
                encoded,
                {
                    "encoding": "base64",
                    "preflightCommitment": "confirmed",
                    "maxRetries": 3,
                },
            ],
        }
        if side == "buy" and before_broadcast is not None:
            await before_broadcast(local_signature, None, "pumpportal_fallback" if jupiter_requested else "pumpportal")
        try:
            broadcast_started = time.perf_counter()
            response_status, rpc_result, execution_provider = await _send_signed_rpc(
                session, rpc_payload, local_signature
            )
            primary_broadcast_ms = (time.perf_counter() - broadcast_started) * 1000
            log.info(
                "Live execution phase=primary_send_rpc side=%s mint=%s http=%s elapsed_ms=%.1f",
                side, mint, response_status, primary_broadcast_ms,
            )
            rpc_error = rpc_result.get("error") if isinstance(rpc_result, dict) else None

            if response_status == 429 or response_status >= 500:
                return {"signature": local_signature, "status": "unknown", "errorCode": "broadcast_response_unknown", "side": side, "mint": mint}

            if side == "buy" and (response_status != 200 or rpc_error or
                                      not isinstance(rpc_result, dict) or
                                      rpc_result.get("result") != local_signature):
                # A signed payload has crossed the trust boundary. Even a
                # provider claiming preflight rejection cannot prove non-execution.
                # Never construct a second BUY here; reconcile the saved signature.
                return {"signature": local_signature, "status": "unknown",
                        "errorCode": "buy_relay_outcome_unverified", "side": side, "mint": mint}

            # -32002 is a definitive preflight/simulation rejection: the RPC did
            # not relay this transaction. It is safe to ask the independent
            # QuickNode endpoint to simulate and relay the exact same signed bytes.
            # Only a definitive preflight rejection permits rebuilding. After
            # acceptance, a missing signature may trigger one identical relay.
            fresh_quote_retry_accepted = False
            used_quicknode = False
            if isinstance(rpc_error, dict) and str(rpc_error.get("code")) == "-32002":
                details = rpc_error.get("data") if isinstance(rpc_error.get("data"), dict) else {}
                sim_logs = details.get("logs") if isinstance(details.get("logs"), list) else []
                # Pump program error 6024 is Overflow, not a generic stale-quote
                # signal. A single fresh-quote rebuild is safe after definitive
                # preflight rejection; if it repeats, report the actual program
                # failure so retry policy/diagnostics can distinguish it. Keep
                # the user's configured slippage unchanged.
                overflow_6024 = any(
                    isinstance(line, str) and (
                        "Error Number: 6024" in line
                        or "custom program error: 0x1788" in line.lower()
                    )
                    for line in sim_logs
                )
                retry_stale_quote = (side == "sell" and overflow_6024)
                if retry_stale_quote:
                    retry_reason = "sell overflow (6024)"
                    log.warning("Pump %s preflight rejection; rebuilding once with a fresh quote at unchanged slippage mint=%s", retry_reason, mint)
                    try:
                        retry_signed = await _build_signed_pumpportal_transaction(session, trade_request, keypair)
                        retry_transaction = VersionedTransaction.from_bytes(retry_signed)
                        retry_signature = str(retry_transaction.signatures[0]) if retry_transaction.signatures else None
                        if not retry_signature or not re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{80,100}", retry_signature):
                            raise LiveExecutionError("signed_retry_signature_missing")
                        local_signature = retry_signature
                        retry_payload = {
                            "jsonrpc": "2.0", "id": 1, "method": "sendTransaction",
                            "params": [
                                base64.b64encode(retry_signed).decode("ascii"),
                                {"encoding": "base64", "preflightCommitment": "confirmed", "maxRetries": 3},
                            ],
                        }
                        retry_http, retry_result, execution_provider = await _send_signed_rpc(
                            session, retry_payload, local_signature
                        )
                        retry_error = retry_result.get("error") if isinstance(retry_result, dict) else None
                        if retry_http == 200 and not retry_error and isinstance(retry_result, dict) and retry_result.get("result"):
                            rpc_result = retry_result
                            rpc_payload = retry_payload
                            response_status = retry_http
                            fresh_quote_retry_accepted = True
                            log.info("Pump sell fresh-quote retry accepted mint=%s", mint)
                        else:
                            retry_code = retry_error.get("code") if isinstance(retry_error, dict) else None
                            retry_data = retry_error.get("data") if isinstance(retry_error, dict) and isinstance(retry_error.get("data"), dict) else {}
                            retry_logs = retry_data.get("logs") if isinstance(retry_data.get("logs"), list) else []
                            retry_overflow = any(
                                isinstance(line, str) and ("Error Number: 6024" in line or "custom program error: 0x1788" in line.lower())
                                for line in retry_logs
                            )
                            # Preserve enough sanitized simulation context to identify
                            # the failing program/instruction. Never log transaction
                            # bytes, wallet material, endpoint URLs, or request bodies.
                            retry_safe_logs = []
                            for line in retry_logs[-20:]:
                                if isinstance(line, str):
                                    line = re.sub(r"https?://\S+", "[url]", line)
                                    retry_safe_logs.append(" ".join(line.split())[:240])
                            retry_failing_program = None
                            for line in reversed(retry_logs):
                                if isinstance(line, str) and " failed:" in line and line.startswith("Program "):
                                    retry_failing_program = line.split(" ", 2)[1][:64]
                                    break
                            if retry_http == 429 or retry_http >= 500:
                                # The retry transaction may have reached the RPC
                                # despite a rate-limit/server response. Preserve
                                # its locally-derived signature and reconcile it;
                                # never classify this as failed or rebroadcast.
                                log.warning("Pump sell fresh-quote retry outcome inconclusive http=%s rpc_code=%s; signature retained for reconciliation", retry_http, retry_code)
                                return {"signature": local_signature, "status": "unknown", "errorCode": "sell_retry_broadcast_outcome_unknown", "side": side, "mint": mint}
                            if retry_http == 200 and not retry_error:
                                return {"signature": local_signature, "status": "unknown", "errorCode": "sell_retry_broadcast_outcome_unknown", "side": side, "mint": mint}
                            if retry_code == -32003:
                                # Solana -32003 is signature-verification failure,
                                # a definitive rejection before relay.
                                log.warning("Pump sell fresh-quote retry rejected before relay: signature verification failed")
                                raise LiveExecutionError("solana_sell_retry_signature_verification_failed")
                            log.warning(
                                "Pump sell fresh-quote retry rejected http=%s rpc_code=%s overflow_6024=%s failing_program=%s logs=%r",
                                retry_http, retry_code, retry_overflow,
                                retry_failing_program or "unknown", retry_safe_logs,
                            )
                            if side == "sell" and retry_overflow:
                                raise LiveExecutionError("pump_program_overflow_6024_after_fresh_quote")
                            raise LiveExecutionError("solana_" + side + "_fresh_quote_retry_rejected_" + str(retry_code or ("http_" + str(retry_http))))
                    except LiveExecutionError:
                        raise
                    except Exception as exc:
                        log.warning("Pump sell fresh-quote retry inconclusive (%s); chain reconciliation required before retry", type(exc).__name__)
                        return {"signature": local_signature, "status": "unknown", "errorCode": "sell_retry_broadcast_outcome_unknown", "side": side, "mint": mint}
                else:
                    # For non-6024 simulation failures, retain the existing safe
                    # failover policy; only a definite preflight rejection is
                    # eligible for an alternate RPC relay.
                    pass
                if not fresh_quote_retry_accepted:
                    safe_logs = []
                    for line in sim_logs[-20:]:
                        if isinstance(line, str):
                            line = re.sub(r"https?://\S+", "[url]", line)
                            safe_logs.append(" ".join(line.split())[:240])
                    failing_program = None
                    for line in reversed(sim_logs):
                        if isinstance(line, str) and " failed:" in line and line.startswith("Program "):
                            failing_program = line.split(" ", 2)[1][:64]
                            break
                    log.warning(
                        "Solana preflight rejected provider=helius code=-32002 err=%r failing_program=%s logs=%r",
                        details.get("err"), failing_program or "unknown", safe_logs,
                    )
                    # Original preflight was definitive. Try the same signed bytes with
                    # another available provider, preserving ambiguity if any send times out.
                    fallback_status, fallback_result, fallback_provider = await _send_signed_rpc(
                        session, rpc_payload, local_signature, exclude=(execution_provider,)
                    )
                    fallback_error = fallback_result.get("error") if isinstance(fallback_result, dict) else None
                    if fallback_status == 200 and not fallback_error and isinstance(fallback_result, dict) and fallback_result.get("result"):
                        rpc_result = fallback_result
                        rpc_error = None
                        response_status = fallback_status
                        used_quicknode = fallback_provider != "helius"
                        log.info("Solana identical send failover accepted provider=%s after preflight rejection", fallback_provider)
                    elif fallback_provider == "none":
                        raise LiveExecutionError("solana_transaction_rejected_-32002")
                    elif fallback_status == 429 or fallback_status >= 500 or (fallback_status == 200 and not fallback_error):
                        return {"signature": local_signature, "status": "unknown", "errorCode": "broadcast_response_unknown", "side": side, "mint": mint}
                    else:
                        fallback_code = fallback_error.get("code") if isinstance(fallback_error, dict) else None
                        raise LiveExecutionError("solana_transaction_rejected_" + str(fallback_code or ("http_" + str(fallback_status))))

    
            if response_status == 429 or response_status >= 500:
                return {"signature": local_signature, "status": "unknown", "errorCode": "broadcast_response_unknown", "side": side, "mint": mint}
            if response_status != 200 or (isinstance(rpc_result, dict) and rpc_result.get("error")):
                error_code = None
                error_message = None
                if isinstance(rpc_error, dict):
                    raw_code = rpc_error.get("code")
                    if isinstance(raw_code, (int, str)) and len(str(raw_code)) <= 32:
                        error_code = str(raw_code)
                    raw_message = rpc_error.get("message")
                    if isinstance(raw_message, str):
                        error_message = " ".join(raw_message.split())[:240]
                safe_code = error_code or "http_" + str(response_status)
                log.warning(
                    "Solana sendTransaction rejected http=%s rpc_code=%s rpc_message=%r",
                    response_status, error_code, error_message,
                )
                raise LiveExecutionError("solana_transaction_rejected_" + safe_code)
            if not isinstance(rpc_result, dict) or not rpc_result.get("result"):
                return {"signature": local_signature, "status": "unknown", "errorCode": "broadcast_response_unknown", "side": side, "mint": mint}
            signature = str(rpc_result["result"])
            if signature != local_signature:
                return {"signature": local_signature, "status": "unknown", "errorCode": "broadcast_signature_mismatch", "side": side, "mint": mint}
        except LiveExecutionError:
            if side == "buy":
                return {"signature": local_signature, "status": "unknown",
                        "errorCode": "buy_relay_outcome_unverified", "side": side, "mint": mint}
            raise
        except Exception as exc:
            log.warning("Solana transaction broadcast outcome unknown (%s)", type(exc).__name__)
            return {"signature": local_signature, "status": "unknown", "errorCode": "broadcast_response_unknown", "side": side, "mint": mint}

        # A signature means broadcast was accepted. Confirm through the shared
        # read path so an exhausted/limited Helius response falls back to QuickNode.
        confirmation_started = time.perf_counter()
        log.info(
            "Live execution phase=broadcast_accepted side=%s mint=%s prepare_signed_ms=%.1f primary_send_rpc_ms=%.1f",
            side, mint, prepare_signed_ms, primary_broadcast_ms,
        )
        # Helius-only polling caused false unknown orders when Helius stopped serving
        # status reads even though sendTransaction had returned a signature.
        for attempt in range(4):
            try:
                status = await fetch_signature_status(signature)
                classification = classify_signature_status(status)
                if classification == "failed":
                    log.info(
                        "Live execution phase=confirmation side=%s mint=%s outcome=failed elapsed_ms=%.1f",
                        side, mint, (time.perf_counter() - confirmation_started) * 1000,
                    )
                    return {"signature": signature, "status": "failed", "errorCode": "confirmed_sell_chain_failure" if side == "sell" else "solana_transaction_failed", "slot": (status or {}).get("slot"), "side": side, "mint": mint}
                if classification == "confirmed":
                    log.info(
                        "Live execution phase=confirmation side=%s mint=%s outcome=confirmed elapsed_ms=%.1f",
                        side, mint, (time.perf_counter() - confirmation_started) * 1000,
                    )
                    return {
                        "signature": signature,
                        "status": "confirmed",
                        "slot": status.get("slot"),
                        "side": side,
                        "mint": mint,
                    }
                if attempt == 1 and status is None and not used_quicknode:
                    await _relay_identical_signed_transaction(rpc_payload, signature)
            except Exception as exc:
                log.warning("Solana confirmation lookup inconclusive (%s)", type(exc).__name__)
            if attempt < 3:
                await asyncio.sleep(1.0)
        log.info(
            "Live execution phase=confirmation side=%s mint=%s outcome=timeout elapsed_ms=%.1f",
            side, mint, (time.perf_counter() - confirmation_started) * 1000,
        )
        return {"signature": signature, "status": "unknown", "errorCode": "confirmation_timeout", "side": side, "mint": mint}


