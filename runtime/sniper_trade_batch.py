"""Bounded, ordered ingestion: one RPC per batch, one Paper step per inserted event."""
from __future__ import annotations

import asyncio
import logging
import time

log = logging.getLogger("zombcash.sniper.trade_batch")
RPC = "rpc/sniper_trade_upsert_batch"
MAX_BATCH = 16
FLUSH_SECONDS = 0.20
QUEUE_LIMIT = 512
SOURCE_ERRORS = {
    "pumpdev": ("pumpdevTradePersistErrors", "pumpdevLastError"),
    "pumpportal": ("pumpportalTradePersistErrors", "pumpportalTradeLastError"),
    "shrine": ("shrineTradePersistErrors", "shrineTradeLastError"),
    "helius_standard_ws": ("heliusPersistErrors", "heliusError"),
}


class TradeBatchWriter:
    def __init__(self, request, state, *, batch_size=MAX_BATCH, flush_seconds=FLUSH_SECONDS,
                 queue_size=QUEUE_LIMIT):
        self.request = request
        self.state = state
        self.queue = asyncio.Queue(maxsize=queue_size)
        self.batch_size = max(1, min(MAX_BATCH, batch_size))
        self.flush_seconds = flush_seconds
        self.last_log_at = 0.0
        self.metrics = state["tradeBatch"] = {
            "status": "active", "queued": 0, "pending": 0, "peakPending": 0,
            "rpcAttempts": 0, "batchesCommitted": 0, "inserted": 0, "duplicates": 0,
            "ignored": 0, "rejected": 0, "unconfirmed": 0, "retries": 0,
            "lastBatchSize": 0, "lastCommitAt": None, "lastError": None,
            "lastBatchAgeMs": 0, "maxBatchAgeMs": 0, "lastRpcMs": 0,
        }

    @staticmethod
    async def supported(request):
        result = await request("POST", RPC, payload={"p_events": []})
        return isinstance(result, dict) and result.get("results") == []

    async def enqueue(self, event):
        # A full queue blocks producers; do not silently discard trades.
        await self.queue.put((dict(event), time.monotonic()))
        self.metrics["queued"] += 1
        self.metrics["pending"] += 1
        self.metrics["peakPending"] = max(self.metrics["peakPending"], self.metrics["pending"])

    def _source_failure(self, event, error):
        error_key, last_key = SOURCE_ERRORS.get(event.get("source"), (None, None))
        if error_key:
            self.state[error_key] = int(self.state.get(error_key, 0)) + 1
            self.state[last_key] = error

    def _record(self, event, result):
        source = event.get("source")
        if result.get("error"):
            self.metrics["rejected"] += 1
            self._source_failure(event, "batch_event_rejected")
            log.warning("[Sniper] Trade batch rejected one event code=%s source=%s",
                        result.get("code"), source)
        elif result.get("duplicate"):
            self.metrics["duplicates"] += 1
        elif result.get("ignored"):
            self.metrics["ignored"] += 1
            if source == "helius_standard_ws":
                self.state["heliusTradesSkipped"] = int(self.state.get("heliusTradesSkipped", 0)) + 1
        else:
            self.metrics["inserted"] += 1
            self.state["tradesReceived"] = int(self.state.get("tradesReceived", 0)) + 1
            self.state["lastTradeAt"] = int(time.time() * 1000)
            _, last_key = SOURCE_ERRORS.get(source, (None, None))
            if last_key:
                self.state[last_key] = None
            if source == "shrine":
                self.state["shrineTradeLastInvalidReason"] = None
            if source == "helius_standard_ws":
                self.state["heliusTradesPersisted"] = int(self.state.get("heliusTradesPersisted", 0)) + 1
                self.state["heliusLastSignature"] = event["signature"][:128]

    async def _persist(self, events):
        # Exact replay is safe: the unique signature gates the Paper hook.
        # Do not retry other RPC writes or fall back to individual ambiguous writes.
        for attempt in range(4):
            self.metrics["rpcAttempts"] += 1
            try:
                started = time.monotonic()
                response = await self.request("POST", RPC, payload={"p_events": events})
                self.metrics["lastRpcMs"] = round((time.monotonic() - started) * 1000)
                results = response.get("results") if isinstance(response, dict) else None
                if (not isinstance(results, list) or len(results) != len(events)
                    or any(not isinstance(r, dict) or not (
                        r.get("error") or r.get("duplicate") or r.get("ignored")
                        or r.get("signature") == e.get("signature", "")[:128] and r.get("side") in {"buy", "sell"}
                    ) for e, r in zip(events, results))):
                    raise RuntimeError("invalid_trade_batch_response")
                for event, result in zip(events, results):
                    self._record(event, result)
                self.metrics["batchesCommitted"] += 1
                self.metrics["lastBatchSize"] = len(events)
                self.metrics["lastCommitAt"] = int(time.time() * 1000)
                self.metrics["lastError"] = None
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.metrics["lastError"] = type(exc).__name__
                if attempt < 3:
                    self.metrics["retries"] += 1
                    await asyncio.sleep(2 ** (attempt + 1))
        # A timeout may have committed. Count unknown outcomes, not confirmed loss.
        self.metrics["unconfirmed"] += len(events)
        for event in events:
            self._source_failure(event, "batch_outcome_unconfirmed")
        log.error("[Sniper] Trade batch outcome unconfirmed after four attempts events=%s", len(events))

    async def run(self):
        while True:
            first, queued_at = await self.queue.get()
            events = [first]
            try:
                deadline = queued_at + self.flush_seconds
                while len(events) < self.batch_size:
                    try:
                        item = self.queue.get_nowait()
                    except asyncio.QueueEmpty:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        try:
                            item = await asyncio.wait_for(self.queue.get(), remaining)
                        except asyncio.TimeoutError:
                            break
                    events.append(item[0])
                await self._persist(events)
                age = round((time.monotonic() - queued_at) * 1000)
                self.metrics["lastBatchAgeMs"] = age
                self.metrics["maxBatchAgeMs"] = max(self.metrics["maxBatchAgeMs"], age)
                now = time.monotonic()
                if now - self.last_log_at >= 60:
                    self.last_log_at = now
                    log.info("[Sniper] Trade batch queued=%s batches=%s rpc=%s inserted=%s duplicates=%s "
                             "ignored=%s rejected=%s unconfirmed=%s pending=%s age_ms=%s",
                             *(self.metrics[k] for k in ("queued", "batchesCommitted", "rpcAttempts",
                                "inserted", "duplicates", "ignored", "rejected", "unconfirmed",
                                "pending", "lastBatchAgeMs")))
            except asyncio.CancelledError:
                self.metrics["unconfirmed"] += len(events)
                raise
            finally:
                for _ in events:
                    self.queue.task_done()
                self.metrics["pending"] -= len(events)

    async def stop(self, task, timeout=10):
        # Producers must be stopped before this call.
        try:
            await asyncio.wait_for(self.queue.join(), timeout)
        except asyncio.TimeoutError:
            log.error("[Sniper] Trade batch drain timed out pending=%s", self.metrics["pending"])
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            queued = self.queue.qsize()
            self.metrics["unconfirmed"] += queued
            self.metrics["status"] = "stopped"
            if queued:
                log.error("[Sniper] Trade batch shutdown left %s queued events", queued)
