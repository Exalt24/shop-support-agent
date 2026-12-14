"""Notice a WAHA that died without saying so.

A killed WAHA process sends no `session.status` webhook, so the receiver alone would go on reporting fresh data while nothing arrives.
The watchdog asks `GET /api/sessions/{session}` every few seconds (a read) and turns what it sees into the same status events the webhook
would have carried: UNREACHABLE when the server does not answer, the real status when it does. An outage then opens a gap and marks every
answer stale; the return to WORKING closes it through the ordinary back-fill. It never sends anything.
"""
from __future__ import annotations

import threading
import time
from typing import Callable

from .backfill import BackfillError, Backfiller, WahaReader
from .ingest import Ingest

UNREACHABLE = "UNREACHABLE"


class Watchdog:
    def __init__(self, ingest: Ingest, waha: WahaReader, backfiller: Backfiller, *, interval: float = 5.0, clock: Callable[[], float] = time.time):
        self.ingest, self.waha, self.backfiller, self.interval, self.clock = ingest, waha, backfiller, interval, clock
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def tick(self) -> str:
        """One probe. Returns what it did: ok, outage, or recovered."""
        try:
            seen = self.waha.session_status()
        except BackfillError:
            seen = UNREACHABLE
        known = self.ingest.current_status()
        if seen == known or (known is None and seen == UNREACHABLE):
            return "ok"
        out = self.ingest.handle_event({"event": "session.status", "session": self.ingest.session, "timestamp": int(self.clock() * 1000),
                                        "payload": {"status": seen, "statuses": [], "data": None}})
        gap = out.get("backfill_gap")
        if gap is not None:
            self.backfiller.run(gap)
        return "recovered" if seen == "WORKING" else "outage"

    def start(self) -> "Watchdog":
        def loop() -> None:
            while not self._stop.wait(self.interval):
                try:
                    self.tick()
                except Exception:               # a probe must never take the receiver down; the next tick tries again
                    continue
        self._thread = threading.Thread(target=loop, daemon=True, name="wabrain-watchdog")
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
