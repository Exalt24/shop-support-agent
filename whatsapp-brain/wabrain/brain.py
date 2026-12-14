"""The read side. Every answer carries the data freshness and, for every message it cites, who wrote it and when.

Nothing here writes. It connects as the `wabrain_reader` role with read only transactions (wabrain/db.py), so a bug here cannot change data.
Times are stored in UTC as delivered and converted to the owner's time zone only when a result is built.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

from psycopg.rows import dict_row

from . import db, rules
from .config import Settings

MAX_ROWS = 200000     # one read loads at most this many messages; a team chat history of a few years is well under it
OWNER = "OWNER"


@dataclass(frozen=True)
class Msg:
    id: str
    chat_id: str
    chat: str
    sender_id: str | None
    sender_name: str | None
    from_me: bool
    body: str
    has_media: bool
    sent_at: datetime
    source: str


class Brain:
    def __init__(self, settings: Settings, *, clock: Callable[[], float] = time.time):
        if not settings.reader_dsn:
            raise ValueError("a reader dsn is required: the read side only connects as the read only role")
        self.s, self.clock = settings, clock
        self.tz = ZoneInfo(settings.owner_tz)

    # ---- plumbing ----------------------------------------------------------------------------------------------------
    def _rows(self, sql: str, params: Any = None) -> list[dict]:
        with db.connect(self.s.reader_dsn, self.s.schema, read_only=True) as c:
            c.row_factory = dict_row
            return c.execute(sql, params).fetchall()

    def now(self) -> datetime:
        return datetime.fromtimestamp(self.clock(), tz=timezone.utc)

    def local(self, dt: datetime) -> str:
        return dt.astimezone(self.tz).strftime("%Y-%m-%d %H:%M") + " " + self.s.owner_tz

    def parse_when(self, text: str | None, *, end_of_day: bool = False) -> datetime | None:
        """'today', 'yesterday', '6h', '2d' or an ISO date or datetime (no zone means the owner's zone)."""
        if text is None or not str(text).strip():
            return None
        t, now = str(text).strip().lower(), self.now()
        midnight = now.astimezone(self.tz).replace(hour=0, minute=0, second=0, microsecond=0)
        if t == "today":
            return midnight.astimezone(timezone.utc)
        if t == "yesterday":
            return (midnight - timedelta(days=1)).astimezone(timezone.utc)
        m = re.fullmatch(r"(\d+)\s*(h|hr|hrs|hour|hours|d|day|days)", t)
        if m:
            n, unit = int(m.group(1)), m.group(2)
            return now - (timedelta(hours=n) if unit.startswith("h") else timedelta(days=n))
        try:
            parsed = datetime.fromisoformat(str(text).strip())
        except ValueError as e:
            raise ValueError("cannot read %r as a time: use today, yesterday, 6h, 2d or an ISO date like 2026-12-14" % text) from e
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=self.tz)
            if end_of_day and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(text).strip()):
                parsed = parsed + timedelta(days=1)
        return parsed.astimezone(timezone.utc)

    def messages(self, start: datetime, end: datetime | None = None) -> list[Msg]:
        rows = self._rows(
            "select m.msg_id, m.chat_id, c.label, m.sender_id, m.sender_name, m.from_me, m.body, m.has_media, m.sent_at, m.source "
            "from messages m join approved_chats c on c.chat_id = m.chat_id "
            "where m.sent_at >= %s and m.sent_at < %s order by m.chat_id, m.sent_at, m.msg_id limit %s",
            (start, end or self.now() + timedelta(days=1), MAX_ROWS))
        return [Msg(r["msg_id"], r["chat_id"], r["label"], r["sender_id"], r["sender_name"], r["from_me"], r["body"], r["has_media"],
                    r["sent_at"], r["source"]) for r in rows]

    # ---- freshness and citation ------------------------------------------------------------------------------------------
    def freshness(self) -> dict:
        st = self._rows("select status, status_at, last_event_at from session_state where session = %s", (self.s.session,))
        gap = self._rows("select started_at, last_error from gaps where session = %s and backfilled_at is null order by started_at limit 1",
                         (self.s.session,))
        last = self._rows("select max(m.sent_at) as t from messages m join approved_chats c on c.chat_id = m.chat_id")[0]["t"]
        reasons: list[str] = []
        status = st[0]["status"] if st else None
        if not st:
            reasons.append("no session status has been received yet")
        elif status != "WORKING":
            reasons.append("the WhatsApp session is %s (since %s)" % (status, self.local(st[0]["status_at"])))
        if gap:
            why = "; last back-fill attempt failed: %s" % gap[0]["last_error"] if gap[0]["last_error"] else ""
            reasons.append("messages after %s may be missing until the back-fill finishes%s" % (self.local(gap[0]["started_at"]), why))
        return {"stale": bool(reasons), "stale_reasons": reasons, "session_status": status,
                "session_status_since": self.local(st[0]["status_at"]) if st else None,
                "last_message_at": self.local(last) if last else None, "last_message_at_utc": last.isoformat() if last else None,
                "last_event_at": self.local(st[0]["last_event_at"]) if st else None,
                "open_gap_since": self.local(gap[0]["started_at"]) if gap else None,
                "checked_at": self.local(self.now()), "timezone": self.s.owner_tz}

    def cite(self, m: Msg, **extra: Any) -> dict:
        who = m.sender_name or m.sender_id or "unknown sender"
        if m.from_me and not m.sender_name:
            who = "you (owner)"
        return {"id": m.id, "chat": m.chat, "sender": who, "sender_id": m.sender_id, "from_me": m.from_me,
                "sent_at_local": self.local(m.sent_at), "sent_at_utc": m.sent_at.isoformat(),
                "text": m.body if m.body else ("[media message]" if m.has_media else ""), **extra}

    def _result(self, **fields: Any) -> dict:
        return {"freshness": self.freshness(), **fields}

    # ---- identity ---------------------------------------------------------------------------------------------------------
    def _owner(self, owner: str | None, msgs: list[Msg]) -> tuple[set[str], list[str]]:
        ids, aliases = set(self.s.owner_ids), list(self.s.owner_aliases)
        if owner:
            if "@" in owner or owner.isdigit():
                ids.add(owner)
            else:
                aliases.append(owner)
                ids.update(m.sender_id for m in msgs if m.sender_id and m.sender_name and m.sender_name.lower() == owner.lower())
        return ids, aliases

    @staticmethod
    def _is_owner(m: Msg, ids: set[str]) -> bool:
        return m.from_me or (m.sender_id is not None and m.sender_id in ids)

    # ---- the five questions ------------------------------------------------------------------------------------------------
    def what_did_i_miss(self, since: str = "today", limit: int = 200) -> dict:
        start = self.parse_when(since) or self.parse_when("today")
        msgs = self.messages(start)
        ids, _ = self._owner(None, msgs)
        theirs = sorted((m for m in msgs if not self._is_owner(m, ids)), key=lambda m: (m.sent_at, m.id))
        per_chat: dict[str, int] = {}
        for m in theirs:
            per_chat[m.chat] = per_chat.get(m.chat, 0) + 1
        shown = theirs[-limit:] if limit else theirs
        return self._result(since=self.local(start), message_count=len(theirs), per_chat=per_chat, truncated=len(shown) < len(theirs),
                            messages=[self.cite(m) for m in shown])

    def _waiting(self, msgs: list[Msg], ids: set[str], aliases: list[str]) -> list[Msg]:
        last_reply: dict[str, datetime] = {}
        for m in msgs:
            if self._is_owner(m, ids) and (m.chat_id not in last_reply or m.sent_at > last_reply[m.chat_id]):
                last_reply[m.chat_id] = m.sent_at
        out = []
        for m in msgs:
            if self._is_owner(m, ids):
                continue
            if not (rules.is_question(m.body) or rules.is_request(m.body)) or not rules.addresses(m.body, aliases, ids):
                continue
            if m.chat_id in last_reply and last_reply[m.chat_id] > m.sent_at:
                continue
            out.append(m)
        return sorted(out, key=lambda m: (m.sent_at, m.id))

    def who_is_waiting_on_me(self, owner: str | None = None, days: int = 14) -> dict:
        now = self.now()
        # The owner's replies can be older than the window, so read the whole history once and cut the candidates.
        msgs = self.messages(now - timedelta(days=3650))
        ids, aliases = self._owner(owner, msgs)
        cutoff = now - timedelta(days=days)
        waiting = [m for m in self._waiting(msgs, ids, aliases) if m.sent_at >= cutoff]
        people: dict[str, dict] = {}
        for m in waiting:
            key = m.sender_id or m.sender_name or "unknown sender"
            p = people.setdefault(key, {"person": m.sender_name or m.sender_id or "unknown sender", "waiting_count": 0, "messages": []})
            p["waiting_count"] += 1
            p["messages"].append(self.cite(m))
        return self._result(window_days=days, owner_ids_used=sorted(ids), owner_aliases_used=aliases,
                            people=sorted(people.values(), key=lambda p: p["messages"][0]["sent_at_utc"]), waiting_message_count=len(waiting))

    def _tasks(self, msgs: list[Msg], ids: set[str], aliases: list[str]) -> list[tuple[Msg, str, str]]:
        """Open tasks as (message, assignee key, assignee label). See rules.py and docs/whatsapp-brain.md for the rule and its limits."""
        by_chat: dict[str, list[Msg]] = {}
        for m in msgs:
            by_chat.setdefault(m.chat_id, []).append(m)
        out: list[tuple[Msg, str, str]] = []
        for chat_msgs in by_chat.values():
            people: dict[str, str] = {}
            for m in chat_msgs:
                if not self._is_owner(m, ids) and m.sender_id:
                    people.setdefault(m.sender_id, m.sender_name or m.sender_id)
            open_tasks: list[tuple[Msg, str, str]] = []
            for m in chat_msgs:
                author = OWNER if self._is_owner(m, ids) else (m.sender_id or "unknown")
                if rules.is_done(m.body):
                    # A done message closes the latest open task that names its author; failing that, the latest unassigned
                    # task somebody else asked for.
                    for i in range(len(open_tasks) - 1, -1, -1):
                        if open_tasks[i][1] == author:
                            del open_tasks[i]
                            break
                    else:
                        for i in range(len(open_tasks) - 1, -1, -1):
                            if open_tasks[i][1] == "unassigned" and open_tasks[i][0].sender_id != m.sender_id:
                                del open_tasks[i]
                                break
                if rules.is_request(m.body):
                    key, label = self._assignee(m, author, people, ids, aliases)
                    open_tasks.append((m, key, label))
            out.extend(open_tasks)
        return sorted(out, key=lambda t: (t[0].sent_at, t[0].id))

    def _assignee(self, m: Msg, author: str, people: dict[str, str], ids: set[str], aliases: list[str]) -> tuple[str, str]:
        found: list[tuple[int, str, str]] = []
        for digits in rules.mentions_in(m.body):
            if any(n.startswith(digits) or digits.startswith(n) for n in rules.numbers_of(ids) if n):
                found.append((m.body.find("@" + digits), OWNER, "you (owner)"))
                continue
            for pid, name in people.items():
                if pid.split("@", 1)[0].startswith(digits):
                    found.append((m.body.find("@" + digits), pid, name))
        for alias in aliases:
            hit = re.search(r"(?<!\w)%s(?!\w)" % re.escape(alias), m.body, re.IGNORECASE) if alias else None
            if hit:
                found.append((hit.start(), OWNER, "you (owner)"))
        for pid, name in people.items():
            first = name.split()[0] if name.split() else ""
            hit = re.search(r"(?<!\w)%s(?!\w)" % re.escape(first), m.body, re.IGNORECASE) if len(first) >= 3 else None
            if hit and pid != author:
                found.append((hit.start(), pid, name))
        found = [f for f in found if f[1] != author]
        if not found:
            return "unassigned", "unassigned"
        found.sort(key=lambda f: f[0])
        return found[0][1], found[0][2]

    def open_tasks(self, days: int = 30) -> dict:
        now = self.now()
        msgs = self.messages(now - timedelta(days=days))
        ids, aliases = self._owner(None, msgs)
        tasks = self._tasks(msgs, ids, aliases)
        return self._result(window_days=days, task_count=len(tasks),
                            tasks=[{"assignee": label, "requested_by": self.cite(m)["sender"], "message": self.cite(m)} for m, _, label in tasks])

    def search_project(self, term: str, from_date: str | None = None, to_date: str | None = None, limit: int = 50) -> dict:
        if not term or not term.strip():
            raise ValueError("term is required")
        start = self.parse_when(from_date) or datetime(1970, 1, 1, tzinfo=timezone.utc)
        end = self.parse_when(to_date, end_of_day=True) or self.now() + timedelta(days=1)
        rows = self._rows(
            "select m.msg_id, m.chat_id, c.label, m.sender_id, m.sender_name, m.from_me, m.body, m.has_media, m.sent_at, m.source, "
            "ts_rank(m.tsv, q) as rank, ts_headline('simple', m.body, q, 'MaxWords=30, MinWords=8') as match "
            "from messages m join approved_chats c on c.chat_id = m.chat_id, websearch_to_tsquery('simple', %s) q "
            "where m.tsv @@ q and m.sent_at >= %s and m.sent_at < %s order by m.sent_at desc, m.msg_id limit %s",
            (term, start, end, limit))
        hits = [self.cite(Msg(r["msg_id"], r["chat_id"], r["label"], r["sender_id"], r["sender_name"], r["from_me"], r["body"],
                              r["has_media"], r["sent_at"], r["source"]), match=r["match"], rank=round(float(r["rank"]), 4)) for r in rows]
        return self._result(term=term, **{"from": self.local(start) if from_date else None, "to": self.local(end) if to_date else None},
                            hit_count=len(hits), hits=hits)

    def needs_attention(self, days: int = 14) -> dict:
        now = self.now()
        msgs = self.messages(now - timedelta(days=3650))
        ids, aliases = self._owner(None, msgs)
        cutoff = now - timedelta(days=days)
        items: dict[str, dict] = {}
        for m in self._waiting(msgs, ids, aliases):
            if m.sent_at >= cutoff:
                items[m.id] = {"reasons": ["asks you something or makes a request that mentions you, and you have not written in that chat since"],
                               "message": self.cite(m)}
        for m, key, _ in self._tasks([x for x in msgs if x.sent_at >= now - timedelta(days=30)], ids, aliases):
            if key == OWNER:
                item = items.setdefault(m.id, {"reasons": [], "message": self.cite(m)})
                item["reasons"].append("an open task assigned to you")
        ordered = sorted(items.values(), key=lambda i: i["message"]["sent_at_utc"])
        return self._result(window_days=days, item_count=len(ordered), items=ordered)

    # ---- ChatGPT's search and fetch shape ---------------------------------------------------------------------------------
    def url_for(self, msg_id: str) -> str:
        base = self.s.public_base_url.rstrip("/")
        return "%s/messages/%s" % (base, msg_id) if base else ""

    def fetch_message(self, msg_id: str) -> dict:
        rows = self._rows("select chat_id, sent_at from messages where msg_id = %s", (msg_id,))
        if not rows:
            raise ValueError("no such message among the approved chats")
        around = [m for m in self.messages(rows[0]["sent_at"] - timedelta(hours=6), rows[0]["sent_at"] + timedelta(hours=6))
                  if m.chat_id == rows[0]["chat_id"]]
        target = next((m for m in around if m.id == msg_id), None)
        if target is None:
            raise ValueError("no such message among the approved chats")
        return {"target": self.cite(target), "context": [self.cite(m) for m in around]}


def render(result: dict) -> str:
    """The text a model reads first: the freshness line, then every cited message as `[time | chat | sender] text`."""
    f = result["freshness"]
    head = ("DATA STALE: " + "; ".join(f["stale_reasons"])) if f["stale"] else "DATA CURRENT"
    lines = [head + ". Session %s. Last stored message: %s. Checked %s." % (f["session_status"], f["last_message_at"], f["checked_at"])]

    def line(c: dict) -> str:
        return "[%s | %s | %s] %s" % (c["sent_at_local"], c["chat"], c["sender"], c["text"])

    for key in ("messages", "hits"):
        for c in result.get(key, []):
            lines.append(line(c))
    for p in result.get("people", []):
        lines.append("%s is waiting on you (%d):" % (p["person"], p["waiting_count"]))
        lines.extend("  " + line(c) for c in p["messages"])
    for t in result.get("tasks", []):
        lines.append("Open task for %s, asked by %s: %s" % (t["assignee"], t["requested_by"], line(t["message"])))
    for i in result.get("items", []):
        lines.append("%s: %s" % ("; ".join(i["reasons"]), line(i["message"])))
    for key, empty in (("messages", "No messages in that window."), ("hits", "No matching messages in the approved chats."),
                       ("people", "Nobody is waiting on you."), ("tasks", "No open tasks."), ("items", "Nothing needs your attention.")):
        if key in result and not result[key]:
            lines.append(empty)
    if "target" in result:
        lines.append("Message: " + line(result["target"]))
        lines.append("Context:")
        lines.extend("  " + line(c) for c in result["context"])
    return "\n".join(lines)
