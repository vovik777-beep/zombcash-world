"""Bounded, observation-only CREATE lane; never blocks the market receivers."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass

from pre_launch_entry import (
    PreLaunchCreate, build_source_attribution, confirmed_pump_create_curve,
    pre_launch_enabled, pump_curve_block_reason,
)

log = logging.getLogger("zombcash.sniper.pre_launch_queue")
QUEUE_LIMIT = 128
WORKER_COUNT = 2
MAX_AGE_SECONDS = 25
RECENT_LIMIT = 4096
SOURCES = frozenset({"pumpdev", "pumpportal", "shredstream"})
TERMINAL_REASONS = frozenset({
    "mayhem_token_excluded", "pump_curve_already_completed",
    "pump_curve_non_sol_quote_unsupported",
})


@dataclass(frozen=True)
class CreateObservation:
    mint: str
    signature: str
    source: str
    received_ms: int
    deadline: float
    slot: int = 0
    curve: str = ""
    creator: str = ""

    @property
    def key(self):
        return (self.mint, self.signature)


class PreLaunchCreateQueue:
    """All methods run on the asyncio loop. Offer has no await, RPC or DB I/O."""

    def __init__(self, state, *, limit=QUEUE_LIMIT, enabled=None, clock=time.monotonic):
        self.state = state
        self.queue = asyncio.Queue(maxsize=limit)
        self.pending = set()
        self.recent = OrderedDict()
        self.clock = clock
        self._enabled = enabled or (lambda: pre_launch_enabled(state.get("discoverySourceSettings")))

    def enabled(self):
        return self._enabled()

    def count(self, key):
        metric = "preLaunchQueue" + key
        self.state[metric] = self.state.get(metric, 0) + 1

    def _depth(self):
        self.state["preLaunchQueueDepth"] = self.queue.qsize()

    def clear(self):
        while True:
            try:
                item = self.queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            self.pending.discard(item.key)
            self.queue.task_done()
            self.count("DisabledDropped")
        self.recent.clear()
        self._depth()

    def offer(self, launch, source, *, received_ms=None, slot=0):
        if not self.enabled():
            return False
        if source not in SOURCES or not isinstance(launch, dict):
            return False
        if source != "shredstream" and launch.get("eventType") not in {"create", "create_pool", "new_token"}:
            return False
        mint = str(launch.get("mint") or "").strip()
        signature = str(launch.get("signature") or "").strip()
        if not mint or not signature or len(mint) > 44 or len(signature) > 100:
            self.count("Invalid")
            return False
        now = self.clock()
        received_ms = int(time.time() * 1000) if received_ms is None else received_ms
        age = max(0, (int(time.time() * 1000) - received_ms) / 1000)
        if age >= MAX_AGE_SECONDS:
            self.count("Stale")
            return False
        item = CreateObservation(mint, signature, source, received_ms,
                                 now + MAX_AGE_SECONDS - age, slot,
                                 str(launch.get("bondingCurve") or ""),
                                 str(launch.get("creator") or ""))
        if item.key in self.pending or self.recent.get(item.key, 0) > now:
            self.count("Duplicate")
            return False
        # Prefer fresh observations; never wait for a full queue. Bound memory.
        if self.queue.full():
            older = self.queue.get_nowait()
            self.pending.discard(older.key)
            self.queue.task_done()
            self.count("OverflowDropped")
        self.queue.put_nowait(item)
        self.pending.add(item.key)
        self.count("Accepted")
        self._depth()
        return True

    def finish(self, item, *, remember):
        self.pending.discard(item.key)
        self.queue.task_done()
        if remember:
            self.recent[item.key] = self.clock() + MAX_AGE_SECONDS
            self.recent.move_to_end(item.key)
            while len(self.recent) > RECENT_LIMIT:
                self.recent.popitem(last=False)


async def resolve_confirmed_create(observation, fetch_transaction, fetch_curve, *, enabled):
    """Return (create, reason); None create is unverified, never executable."""
    if not enabled():
        return None, "disabled"
    tx = await asyncio.wait_for(fetch_transaction(observation.signature, attempts=1), timeout=4)
    if not isinstance(tx, dict) or type(tx.get("slot")) is not int or tx["slot"] <= 0:
        return None, "awaiting_confirmation"
    slot = tx["slot"]
    if observation.slot and slot != observation.slot:
        return None, "creation_slot_mismatch"
    meta = tx.get("meta")
    if not isinstance(meta, dict) or "err" not in meta:
        return None, "awaiting_confirmation"
    if meta["err"] is not None:
        return None, "signature_status_chain_error"
    curve = confirmed_pump_create_curve(tx, observation.mint, observation.signature)
    if not curve:
        return None, "confirmed_transaction_not_pump_create"
    if observation.curve and observation.curve != curve:
        return None, "confirmed_creation_curve_mismatch"
    if not enabled():
        return None, "disabled"
    state = await asyncio.wait_for(fetch_curve(observation.mint, force_refresh=True), timeout=4)
    reason = pump_curve_block_reason(state, curve)
    create = PreLaunchCreate(observation.mint, observation.signature, slot, curve, observation.creator)
    return create, reason


async def _persist_ready(item, create, req, *, enabled):
    if not enabled():
        return False
    # Single atomic operation: no observed-row race, no redundant DB round trip.
    result = await asyncio.wait_for(req(
        "POST", "rpc/sniper_pre_launch_create_record_ready", payload={
            "p_mint": create.mint, "p_creation_signature": create.signature,
            "p_creation_slot": create.creation_slot, "p_bonding_curve": create.bonding_curve,
            "p_creator": create.creator or None, "p_event_source": item.source,
            "p_received_at_ms": item.received_ms,
            "p_attribution": build_source_attribution(create, event_source=item.source),
        }), timeout=5)
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise RuntimeError("pre_launch_create_persist_failed")
    return True


async def pre_launch_create_queue_worker(inbox, req, fetch_transaction, fetch_curve):
    """Fixed worker pool. Slow/failed providers cannot block market feeds."""
    async def consume():
        while True:
            if not inbox.enabled():
                inbox.clear()
                inbox.state["preLaunchQueueStatus"] = "disabled"
                await asyncio.sleep(0.5)
                continue
            try:
                item = await asyncio.wait_for(inbox.queue.get(), timeout=0.5)
            except asyncio.TimeoutError:
                continue
            inbox._depth()
            remember = False
            try:
                for attempt in range(3):
                    if not inbox.enabled():
                        break
                    if inbox.clock() >= item.deadline:
                        inbox.count("Stale")
                        break
                    try:
                        if not getattr(req, "db_available", lambda: True)():
                            inbox.count("DatabaseUnavailable")
                            break
                        active = lambda: inbox.enabled() and inbox.clock() < item.deadline
                        create, reason = await resolve_confirmed_create(
                            item, fetch_transaction, fetch_curve, enabled=active)
                        if not active():
                            break
                        if reason in TERMINAL_REASONS or reason in {
                            "signature_status_chain_error", "confirmed_transaction_not_pump_create",
                            "creation_slot_mismatch", "confirmed_creation_curve_mismatch",
                        }:
                            inbox.count("Rejected")
                            inbox.state["preLaunchQueueLastReject"] = reason
                            remember = True
                            break
                        if create is not None and reason is None:
                            if await _persist_ready(item, create, req, enabled=active):
                                inbox.count("Persisted")
                                inbox.state["preLaunchQueueLastSource"] = item.source
                                if item.source == "shredstream":
                                    inbox.state["preLaunchShredPersisted"] = inbox.state.get("preLaunchShredPersisted", 0) + 1
                                    inbox.state["preLaunchShredLastPersistedMint"] = item.mint
                                else:
                                    inbox.state["preLaunchFreeFeedCreatesSeen"] = inbox.state.get("preLaunchFreeFeedCreatesSeen", 0) + 1
                                    inbox.state["preLaunchFreeFeedLastSource"] = item.source
                                remember = True
                                break
                        else:
                            inbox.count("Inconclusive")
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        inbox.count("Errors")
                        inbox.state["preLaunchQueueLastError"] = type(exc).__name__
                    if attempt < 2 and inbox.enabled():
                        await asyncio.sleep(0.35 * (attempt + 1))
                inbox.state["preLaunchQueueStatus"] = "ready" if inbox.enabled() else "disabled"
            finally:
                inbox.finish(item, remember=remember)

    tasks = [asyncio.create_task(consume(), name=f"pre-launch-create-{i}") for i in range(WORKER_COUNT)]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
