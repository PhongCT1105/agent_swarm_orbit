"""Stream ingestor: WS /ws/company/stream -> SQLite (/docs/protocol §4).

State machine
  1. mint single-use ticket (POST /v1/company/ws-ticket), connect with
     after_seq=<stored last_seq> (0 on first boot -> replay the 16-tick ring);
  2. ``hello``: epoch reset if stream_epoch changed or latest_seq < stored seq
     -> record transition, reset cursor to 0, HTTP backfill from 0, request one
     cold-recovery snapshot; ``buffer_evicted_before_seq`` beyond our cursor ->
     record a permanent gap;
  3. packets: persisted idempotently by (stream_epoch, seq) with the cursor in
     the same transaction; a seq jump triggers HTTP cursor backfill;
  4. ``stream_lagged``: HTTP backfill loop while has_more;
  5. disconnect: reconnect with capped backoff 0.5 -> 1 -> 2 -> 5 s and a fresh ticket.
A side task polls the free public market endpoints into ``market_snapshots``.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Optional

import websockets

from .client import ApiError, SpaceRaceClient
from .config import Config, redact
from .db import Store

log = logging.getLogger("groundseg.ingestor")
RECONNECT_BACKOFF = (0.5, 1.0, 2.0, 5.0)


class StreamIngestor:
    def __init__(self, cfg: Config, store: Store, client: Optional[SpaceRaceClient] = None,
                 market_poll_s: float = 15.0, allow_cold_resync: bool = True):
        self.cfg, self.store = cfg, store
        self.client = client or SpaceRaceClient(cfg)
        self.market_poll_s = market_poll_s
        self.allow_cold_resync = allow_cold_resync
        self.epoch: Optional[int] = None
        self.last_seq = 0
        self._stop = asyncio.Event()
        cur = store.cursor()
        if cur:
            self.epoch, self.last_seq = cur

    def stop(self) -> None:
        self._stop.set()

    # ----------------------------------------------------------- backfill
    def backfill(self) -> int:
        """HTTP cursor recovery over the 16-tick ring; dedup by (epoch, seq)."""
        total = 0
        while True:
            page = self.client.stream(after_seq=self.last_seq, limit=1000)
            epoch = int(page.get("stream_epoch", self.epoch or 0))
            if self.epoch is not None and epoch != self.epoch:
                self._epoch_reset(epoch, page, reason="epoch changed during backfill")
                continue
            self.epoch = epoch
            evicted = page.get("buffer_evicted_before_seq")
            pkts = page.get("packets") or []
            if evicted is not None and self.last_seq and evicted > self.last_seq + 1 and \
                    (not pkts or pkts[0]["seq"] > self.last_seq + 1):
                first = pkts[0]["seq"] if pkts else page.get("min_available_seq", evicted)
                self.store.record_gap(epoch, self.last_seq + 1, first - 1, "evicted before backfill")
                log.warning("permanent gap seq %s..%s (evicted)", self.last_seq + 1, first - 1)
            if pkts:
                total += self.store.ingest(epoch, pkts)
                self.last_seq = max(self.last_seq, max(p["seq"] for p in pkts))
            if not page.get("has_more"):
                return total

    def _epoch_reset(self, new_epoch: int, info: dict, reason: str) -> None:
        log.warning("stream epoch reset %s -> %s (%s)", self.epoch, new_epoch, reason)
        if self.epoch is not None:
            self.store.record_gap(self.epoch, self.last_seq + 1, self.last_seq + 1, f"epoch reset: {reason}")
        self.epoch, self.last_seq = new_epoch, 0
        self.store.reset_cursor(new_epoch, 0)
        self.store.record_epoch(new_epoch, info)
        self.store.set_meta("cold_resync_requested", {"epoch": new_epoch, "at": time.time(), "reason": reason})

    def cold_resync(self) -> None:
        """One compact cold-recovery pull (free quota 2 / 16 ticks) stored as a state snapshot."""
        req = self.store.get_meta("cold_resync_requested")
        if not req or not self.allow_cold_resync:
            return
        last = self.store.latest_snapshot("state_snapshots", "telemetry_compact")
        if last and time.time() - last["fetched_at"] < 8 * 2.5:
            return
        try:
            snap = self.client.telemetry_compact()
            self.store.snapshot("state_snapshots", snap.get("tick"), "telemetry_compact", snap)
            self.store.set_meta("cold_resync_requested", None)
            log.info("cold-recovery snapshot stored at tick %s", snap.get("tick"))
        except ApiError as e:
            log.error("cold resync failed: %s", e)

    # ----------------------------------------------------------- hello
    def on_hello(self, h: dict) -> None:
        epoch = int(h.get("stream_epoch", 0))
        latest = int(h.get("latest_seq", 0))
        self.store.record_epoch(epoch, h)
        self.store.set_meta("hello", h)
        if self.epoch is None:
            self.epoch = epoch
            self.store.reset_cursor(epoch, self.last_seq)
        elif epoch != self.epoch or latest < self.last_seq:
            self._epoch_reset(epoch, h, reason=f"hello epoch={epoch} latest_seq={latest} stored_seq={self.last_seq}")
        ev = h.get("buffer_evicted_before_seq")
        if ev is not None and self.last_seq and ev > self.last_seq + 1:
            self.store.record_gap(epoch, self.last_seq + 1, ev - 1, "evicted before reconnect")
            self.store.set_meta("cold_resync_requested", {"epoch": epoch, "at": time.time(), "reason": "eviction gap"})

    # ----------------------------------------------------------- run loop
    async def run(self) -> None:
        market = asyncio.create_task(self._market_loop())
        attempt = 0
        try:
            while not self._stop.is_set():
                try:
                    await self._session()
                    attempt = 0
                except (websockets.ConnectionClosed, OSError, ApiError, asyncio.TimeoutError) as e:
                    log.warning("stream session ended: %s", redact(str(e), self.cfg.token))
                except Exception:  # keep the ingestor alive no matter what
                    log.exception("unexpected ingestor error")
                if self._stop.is_set():
                    break
                delay = RECONNECT_BACKOFF[min(attempt, len(RECONNECT_BACKOFF) - 1)]
                attempt += 1
                await asyncio.sleep(delay)
        finally:
            market.cancel()

    async def _session(self) -> None:
        ticket = await asyncio.to_thread(self.client.ws_ticket)
        url = f"{self.cfg.ws_url}/ws/company/stream?ticket={ticket}&after_seq={self.last_seq}"
        async with websockets.connect(url, max_size=32 * 1024 * 1024, ping_interval=20, ping_timeout=20,
                                      compression="deflate") as ws:
            log.info("stream connected (after_seq=%s)", self.last_seq)
            batch: list = []
            while not self._stop.is_set():
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=1.0 if batch else 30.0)
                except asyncio.TimeoutError:
                    if batch:
                        self._flush(batch)
                        batch = []
                        await asyncio.to_thread(self.cold_resync)
                        continue
                    raise
                msg = json.loads(raw)
                kind = msg.get("kind")
                if "seq" not in msg:
                    if batch:
                        self._flush(batch)
                        batch = []
                    if kind == "hello":
                        self.on_hello(msg)
                        if self.last_seq == 0 or self.store.get_meta("cold_resync_requested"):
                            await asyncio.to_thread(self.backfill)
                    elif kind == "stream_lagged":
                        log.warning("stream_lagged skipped=%s -> HTTP backfill", msg.get("skipped"))
                        await asyncio.to_thread(self.backfill)
                    else:
                        self.store.set_meta(f"control:{kind}", msg)
                    continue
                seq = int(msg["seq"])
                if seq <= self.last_seq and not batch:
                    continue  # duplicate replay
                expected = (batch[-1]["seq"] if batch else self.last_seq) + 1
                if seq > expected and self.last_seq:
                    if batch:
                        self._flush(batch)
                        batch = []
                    log.warning("seq gap %s..%s -> HTTP backfill", expected, seq - 1)
                    await asyncio.to_thread(self.backfill)
                    if seq <= self.last_seq:
                        continue
                batch.append(msg)
                if len(batch) >= 200:
                    self._flush(batch)
                    batch = []

    def _flush(self, batch: list) -> None:
        if not batch:
            return
        n = self.store.ingest(self.epoch or 0, batch)
        self.last_seq = max(self.last_seq, max(p["seq"] for p in batch))
        self.store.set_meta("ingestor_heartbeat", {"at": time.time(), "last_seq": self.last_seq,
                                                   "tick": batch[-1].get("tick"), "new": n})

    async def _market_loop(self) -> None:
        polls = [("macro", self.client.market_macro), ("orderbook", self.client.orderbook),
                 ("rfps", self.client.rfps), ("listings", self.client.listings), ("leaderboard", self.client.leaderboard)]
        while not self._stop.is_set():
            for name, fn in polls:
                try:
                    data = await asyncio.to_thread(fn)
                    tick = data.get("tick") if isinstance(data, dict) else None
                    self.store.snapshot("market_snapshots", tick, name, data)
                except Exception as e:
                    log.warning("market poll %s failed: %s", name, redact(str(e), self.cfg.token))
                await asyncio.sleep(1.0)
            await asyncio.sleep(self.market_poll_s)
