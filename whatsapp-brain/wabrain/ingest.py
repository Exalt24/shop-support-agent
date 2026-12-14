"""The write side: one WAHA webhook event in, at most one row out.

Shapes come from the saved WAHA pages (docs/vendor-contract/waha-*.txt, see docs/whatsapp-brain.md for which line backs which
field). The rules, in the order they run:

1. A `message` or `message.any` event whose chat is not on the approved list is dropped and counted. It is dropped before any
   database call, so an unapproved chat cannot reach the database even by mistake.
2. A message is stored once per WAHA message id. A second delivery of the same id, from the webhook or from a back-fill, changes nothing.
3. Sender names and timestamps are kept as delivered. `sent_at` is the same instant in UTC; the owner's zone is applied when reading.
4. A `session.status` event other than WORKING opens a gap. Data is stale from then until the gap has been back-filled.
5. Nothing here sends a message. There is no WAHA write call anywhere in this package.
"""
from __future__ import annotations

import threading
import time
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

import psycopg
from psycopg.rows import dict_row

from . import db

MESSAGE_EVENTS = ("message", "message.any")
GROUP_SUFFIX = "@g.us"


def chat_of(payload: Mapping[str, Any]) -> str | None:
    """The group a message belongs to: the first of `from` and `to` that ends in @g.us. Anything else is not a group chat."""
    for key in ("from", "to"):
        value = payload.get(key)
        if isinstance(value, str) and value.endswith(GROUP_SUFFIX):
            return value
    return None


def sender_of(event: Mapping[str, Any], payload: Mapping[str, Any]) -> str | None:
    """Who wrote it. In a group `from` is the group, so the author is `participant`; our own messages carry the account in `me`."""
    if payload.get("fromMe"):
        me = event.get("me") or {}
        return me.get("id") or payload.get("participant") or None
    return payload.get("participant") or None


def name_of(event: Mapping[str, Any], payload: Mapping[str, Any]) -> str | None:
    """The display name as delivered. WAHA keeps engine data in `_data`; the WEBJS engine puts the sender's name in notifyName."""
    if payload.get("fromMe"):
        me = event.get("me") or {}
        return me.get("pushName") or None
    data = payload.get("_data")
    if isinstance(data, Mapping):
        name = data.get("notifyName")
        if isinstance(name, str) and name:
            return name
    return None


class Ingest:
    def __init__(self, dsn: str, approved: Mapping[str, str], *, schema: str = "", session: str = "default",
                 clock: Callable[[], float] = time.time):
        self.dsn = dsn
        self.schema = schema
        self.approved = dict(approved)
        self.session = session
        self.clock = clock
        self.counters: Counter[str] = Counter()
        self._me: dict[str, Any] | None = None
        self._conn: psycopg.Connection | None = None
        self._lock = threading.RLock()

    # ---- database access (opened on first use, so a dropped event never needs it) -------------------------------------
    def _db(self) -> psycopg.Connection:
        if self._conn is None or self._conn.closed:
            self._conn = db.connect(self.dsn, self.schema)
            self._conn.row_factory = dict_row
        return self._conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None and not self._conn.closed:
                self._conn.close()
            self._conn = None

    def sync_approved(self) -> None:
        """Write the approved list and labels to the database so reads can refuse everything else."""
        with self._lock:
            c = self._db()
            with c.transaction():
                c.execute("delete from approved_chats where chat_id <> all(%s)", (list(self.approved),))
                for chat_id, label in self.approved.items():
                    c.execute("insert into approved_chats (chat_id, label) values (%s, %s) "
                              "on conflict (chat_id) do update set label = excluded.label", (chat_id, label))

    def current_status(self) -> str | None:
        with self._lock:
            row = self._db().execute("select status from session_state where session = %s", (self.session,)).fetchone()
            return row["status"] if row else None

    # ---- events ---------------------------------------------------------------------------------------------------
    def handle_event(self, event: Any) -> dict:
        """One decoded webhook body. Returns what happened; never raises on a malformed or foreign event."""
        self.counters["events_received"] += 1
        if not isinstance(event, Mapping) or not isinstance(event.get("event"), str):
            self.counters["rejected_shape"] += 1
            return {"result": "rejected_shape"}
        me = event.get("me")
        if isinstance(me, Mapping) and isinstance(me.get("id"), str):      # "me - your own contact, if authenticated and WORKING"
            self._me = {"id": me["id"], "pushName": me.get("pushName")}
        kind = event["event"]
        if kind in MESSAGE_EVENTS:
            payload = event.get("payload")
            if not isinstance(payload, Mapping):
                self.counters["rejected_shape"] += 1
                return {"result": "rejected_shape"}
            return {"result": self.store_message(payload, event, source="webhook")}
        if kind == "session.status":
            return self._status(event)
        self.counters["ignored_event"] += 1
        return {"result": "ignored_event", "event": kind}

    def store_message(self, payload: Mapping[str, Any], event: Mapping[str, Any] | None = None, *, source: str) -> str:
        """Store one message payload (webhook or REST shape). Returns stored, duplicate, dropped_unapproved or rejected_shape."""
        event = event or {}
        if "me" not in event and self._me:         # a REST list has no envelope: our own messages take the account the webhooks named
            event = {**event, "me": self._me}
        self.counters["messages_seen"] += 1
        chat = chat_of(payload)
        if chat not in self.approved:
            self.counters["dropped_unapproved"] += 1
            return "dropped_unapproved"
        msg_id, ts = payload.get("id"), payload.get("timestamp")
        if not isinstance(msg_id, str) or not msg_id or isinstance(ts, bool) or not isinstance(ts, (int, float)):
            self.counters["rejected_shape"] += 1
            return "rejected_shape"
        body = payload.get("body")
        sent_at = datetime.fromtimestamp(float(ts), tz=timezone.utc)
        with self._lock:
            row = self._db().execute(
                "insert into messages (msg_id, chat_id, sender_id, sender_name, from_me, body, has_media, ts_raw, sent_at, source) "
                "values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "on conflict (msg_id) do nothing returning msg_id",
                (msg_id, chat, sender_of(event, payload), name_of(event, payload), bool(payload.get("fromMe")),
                 body if isinstance(body, str) else "", bool(payload.get("hasMedia")), float(ts), sent_at, source)).fetchone()
            if row is not None:
                self._db().execute("update session_state set last_event_at = greatest(last_event_at, %s) where session = %s",
                                   (datetime.fromtimestamp(self.clock(), tz=timezone.utc), self.session))
        outcome = "stored" if row is not None else "duplicate"
        self.counters[outcome if source == "webhook" else "backfill_" + outcome] += 1
        return outcome

    # ---- session status and gaps ---------------------------------------------------------------------------------------
    def _status(self, event: Mapping[str, Any]) -> dict:
        payload = event.get("payload")
        status = payload.get("status") if isinstance(payload, Mapping) else None
        if not isinstance(status, str):
            self.counters["rejected_shape"] += 1
            return {"result": "rejected_shape"}
        ts_ms = event.get("timestamp")
        at = datetime.fromtimestamp((ts_ms / 1000.0) if isinstance(ts_ms, (int, float)) and not isinstance(ts_ms, bool) else self.clock(),
                                    tz=timezone.utc)
        session = event.get("session") if isinstance(event.get("session"), str) else self.session
        self.counters["status_events"] += 1
        with self._lock:
            c = self._db()
            with c.transaction():
                c.execute("insert into session_events (session, status, at) values (%s, %s, %s)", (session, status, at))
                prev = c.execute("select status, status_at, last_event_at from session_state where session = %s for update",
                                 (session,)).fetchone()
                if prev is not None and prev["status_at"] > at:
                    return {"result": "status_older_than_known", "status": status}
                # A hard kill sends no FAILED: the first sign can be STARTING at the restart. So the gap starts at the last time we
                # heard anything while the session was WORKING, never later than the status event that told us.
                gap_start = min(at, prev["last_event_at"]) if prev is not None and prev["status"] == "WORKING" else at
                c.execute("insert into session_state (session, status, status_at, last_event_at) values (%s, %s, %s, %s) "
                          "on conflict (session) do update set status = excluded.status, status_at = excluded.status_at, "
                          "last_event_at = greatest(session_state.last_event_at, excluded.last_event_at)",
                          (session, status, at, at))
                if status != "WORKING":
                    c.execute("insert into gaps (session, started_at, reason) values (%s, %s, %s) "
                              "on conflict (session) where backfilled_at is null do nothing", (session, gap_start, "session " + status))
                    return {"result": "status", "status": status}
                gap = c.execute("update gaps set reconnected_at = coalesce(reconnected_at, %s) "
                                "where session = %s and backfilled_at is null returning id", (at, session)).fetchone()
                return {"result": "status", "status": status, "backfill_gap": gap["id"] if gap else None}

    def open_catchup_gap(self, *, reason: str = "receiver restart", initial_days: int = 0) -> int | None:
        """Called when the receiver starts. Messages may have arrived while it was down, so open a gap from the last thing
        it knew. A brand new database has nothing to extend: it imports `initial_days` of history, or nothing."""
        with self._lock:
            c = self._db()
            last = c.execute("select greatest((select max(sent_at) from messages), "
                             "(select last_event_at from session_state where session = %s)) as t", (self.session,)).fetchone()["t"]
            if last is None:
                if initial_days <= 0:
                    return None
                last, reason = datetime.fromtimestamp(self.clock() - initial_days * 86400, tz=timezone.utc), "initial import"
            row = c.execute("insert into gaps (session, started_at, reason) values (%s, %s, %s) "
                            "on conflict (session) where backfilled_at is null do nothing returning id",
                            (self.session, last, reason)).fetchone()
            if row is None:
                row = c.execute("select id from gaps where session = %s and backfilled_at is null", (self.session,)).fetchone()
            return row["id"]
