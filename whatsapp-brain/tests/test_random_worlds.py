"""Seeded random worlds against a tiny oracle.

Each world is a generated message stream across approved groups, unapproved groups and a one-to-one chat, delivered with repeats, under both
event names, locally out of order, with junk events mixed in, and (in most worlds) a disconnect in the middle: FAILED, messages nobody
receives, WORKING, then a back-fill through a paged REST list. The oracle is the generator's own record of what was said, written without
looking at the code under test. Invariants after each world:

  1. the stored ids are exactly the ids said in approved groups, once each, with sender, name, body, time and from_me as delivered
  2. nothing from an unapproved chat or a one-to-one chat is stored, and the dropped counter equals the number of such deliveries
  3. the counters add up: events in = stored + duplicate + dropped + rejected + ignored
  4. freshness is stale after FAILED, still stale after WORKING until the back-fill is done, then current
  5. replaying the whole delivery changes nothing
  6. who_is_waiting_on_me, what_did_i_miss and search_project give what the oracle says (the oracle works from the generator's labels)
"""
import json
import os
import random
import re
from collections import Counter
from datetime import datetime, timezone

import httpx
import psycopg
import pytest

from wb_helpers import APPROVED, DESIGN, FAMILY, FakeClock, LUIS, MAYA, NINA, OPS, OWNER, rows
from wabrain import db
from wabrain.backfill import Backfiller, WahaReader
from wabrain.brain import Brain
from wabrain.ingest import Ingest

WORLDS = int(os.environ.get("WABRAIN_WORLDS", "300"))
SITE = "120363000000000009@g.us"
CHATS_APPROVED = {OPS: "Ops Crew", DESIGN: "Design Team", SITE: "Site Visits"}
CHATS_UNAPPROVED = [FAMILY, "120363000000000010@g.us"]
ONE_TO_ONE = "111111111111111@lid"
PEOPLE = {MAYA: "Maya Santos", LUIS: "Luis Reyes", NINA: "Nina Cruz"}
NOUNS = ["quote", "roof", "invoice", "logo", "delivery", "budget", "schedule", "contract", "photos", "venue", "permit", "samples"]
VERBS = ["check", "review", "update", "confirm"]
OPENERS = [("", False), ("", False), ("please ", True), ("kindly ", True), ("todo: ", True), ("can you ", True), ("we need to ", True)]
ADDRESS = [("", False), ("", False), ("Marco, ", True), ("@639000000001 ", True), ("Luis, ", False)]
T0 = 1_797_000_000


class World:
    def __init__(self, seed: int):
        self.rng = rng = random.Random(seed)
        self.seed = seed
        self.msgs = []                         # the oracle: everything said, in time order
        ts = T0
        for i in range(rng.randint(12, 45)):
            ts += rng.randint(1, 400)
            chat = rng.choice(list(CHATS_APPROVED) * 3 + CHATS_UNAPPROVED + [ONE_TO_ONE])
            owner = rng.random() < 0.18
            opener, is_req = rng.choice(OPENERS)
            addr, addr_owner = rng.choice(ADDRESS)
            end = rng.choice(["", "?", "."])
            noun = rng.choice(NOUNS)
            body = "%s%s%s the %s%s" % (addr, opener, rng.choice(VERBS), noun, end)
            sender = OWNER if owner else rng.choice(list(PEOPLE))
            self.msgs.append({"id": "%s_%s_W%d%s" % ("true" if owner else "false", chat, i, "" if owner else "_" + sender), "chat": chat,
                              "sender": sender, "owner": owner, "name": "Owner" if owner else PEOPLE[sender], "body": body, "ts": ts,
                              "is_req": is_req, "is_q": end == "?", "addr_owner": addr_owner, "noun": noun})
        self.end = ts

    def payload(self, m):
        p = {"id": m["id"], "timestamp": m["ts"], "from": OWNER if m["owner"] else m["chat"], "fromMe": m["owner"],
             "to": m["chat"] if m["owner"] else OWNER, "body": m["body"], "hasMedia": False, "_data": {"notifyName": m["name"]}}
        if m["chat"] == ONE_TO_ONE:
            p["from"], p["to"] = (OWNER, ONE_TO_ONE) if m["owner"] else (ONE_TO_ONE, OWNER)
        elif not m["owner"]:
            p["participant"] = m["sender"]
        return p

    def event(self, m, kind):
        return {"event": kind, "session": "default", "timestamp": m["ts"] * 1000, "me": {"id": OWNER, "pushName": "Owner"}, "payload": self.payload(m)}

    def rest_handler(self, order, calls):
        def handler(request: httpx.Request) -> httpx.Response:
            m = re.fullmatch(r"/api/default/chats/([^/]+)/messages", request.url.path)
            assert m, request.url.path
            assert request.method == "GET"
            chat = httpx.URL(request.url).path.split("/")[4].replace("%40", "@")
            q = dict(request.url.params)
            calls.append(chat)
            items = [self.payload(x) for x in self.msgs if x["chat"] == chat and x["ts"] >= int(q["filter.timestamp.gte"])]
            items.sort(key=lambda p: p["timestamp"], reverse=(order == "desc"))
            return httpx.Response(200, json=items[int(q["offset"]):int(q["offset"]) + int(q["limit"])])
        return handler


def categorize(ev):
    """The oracle's own classification of one delivered item, from the saved WAHA shapes and the rules in the module docstring."""
    if not isinstance(ev, dict) or not isinstance(ev.get("event"), str):
        return "rejected"
    if ev["event"] == "message.reaction":
        return "ignored"
    payload = ev.get("payload")
    chat = next((payload.get(k) for k in ("from", "to") if str(payload.get(k, "")).endswith("@g.us")), None) if isinstance(payload, dict) else None
    if chat not in CHATS_APPROVED:
        return "unapproved"
    return "approved_ok" if payload.get("id") else "rejected"


def run_world(seed: int, env, admin, stats: Counter):
    w = World(seed)
    rng, tag = w.rng, "seed %d" % seed
    admin.execute("truncate messages, gaps, session_state, session_events, approved_chats restart identity")
    clock = FakeClock(float(T0))
    ing = Ingest(env.admin_dsn, CHATS_APPROVED, schema=env.schema, clock=clock)
    ing.sync_approved()
    brain = Brain(env.settings(approved=CHATS_APPROVED), clock=FakeClock(float(w.end + 3600)))
    order = rng.choice(["asc", "desc"])
    waha = WahaReader("http://waha.test", "k", transport=httpx.MockTransport(w.rest_handler(order, [])))
    backfiller = Backfiller(ing, waha, page_limit=rng.randint(3, 9))
    exp = Counter()                                                   # what the oracle says the receiver was handed

    def feed(ev):
        exp["events"] += 1
        exp[categorize(ev)] += 1
        if isinstance(ev, dict) and isinstance(ev.get("timestamp"), (int, float)):
            clock.t = max(clock.t, ev["timestamp"] / 1000)
        ing.handle_event(ev)

    def status(kind, at):
        exp["events"] += 1
        exp["status"] += 1
        clock.t = max(clock.t, at)
        return ing.handle_event({"event": "session.status", "session": "default", "timestamp": int(at * 1000),
                                 "me": {"id": OWNER, "pushName": "Owner"}, "payload": {"status": kind, "statuses": [], "data": None}})

    def deliveries(idx_range):
        """Webhook events for those messages: repeats, either event name, locally out of order, junk mixed in."""
        evs = []
        for i in idx_range:
            m = w.msgs[i]
            kinds = [["message.any"]] if m["owner"] else [["message"], ["message.any"], ["message", "message.any"]]
            for kind in rng.choice(kinds):
                for _ in range(rng.choice([1, 1, 1, 2, 3])):
                    evs.append((i + rng.uniform(0, 3), w.event(m, kind), m))
        evs.sort(key=lambda t: t[0])
        out = []
        for _, ev, m in evs:
            out.append(ev)
            if rng.random() < 0.08:
                out.append(rng.choice([{"event": "message.reaction", "session": "default", "payload": {"id": "x"}}, "not an event", None, 7,
                                       {"x": 1}, {"event": "message", "payload": dict(w.payload(m), id="")}]))
        return out

    n = len(w.msgs)
    disconnect = rng.random() < 0.8
    a = rng.randrange(0, n - 1) if disconnect else n
    b = min(n, a + rng.randint(1, 12)) if disconnect else n
    stale = []
    status("WORKING", T0)
    for ev in deliveries(range(0, a)):
        feed(ev)
    if disconnect:
        status("FAILED", w.msgs[a]["ts"] - 0.5)
        stale.append(("after FAILED", brain.freshness()["stale"], True))
        out = status("WORKING", w.msgs[b - 1]["ts"] + 0.5)
        stale.append(("WORKING before the back-fill", brain.freshness()["stale"], True))
        assert out["backfill_gap"] is not None, tag
        result = backfiller.run(out["backfill_gap"])
        assert "error" not in result, (tag, result)
        stats["backfilled"] += result["inserted"]
        stale.append(("after the back-fill", brain.freshness()["stale"], False))
        later = deliveries(range(b, n))
        for ev in later + rng.sample(later, k=min(3, len(later))):       # a few retried deliveries after the reconnect
            feed(ev)
    else:
        stale.append(("never disconnected", brain.freshness()["stale"], False))
    for label, got, want in stale:
        assert got is want, (tag, label)
    stats["disconnect_worlds"] += 1 if disconnect else 0

    # 1: stored equals what was said in approved groups, field for field; 2: nothing else is stored
    truth = {m["id"]: m for m in w.msgs if m["chat"] in CHATS_APPROVED}
    got = {r[0]: r for r in admin.execute("select msg_id, chat_id, sender_id, sender_name, from_me, body, ts_raw from messages").fetchall()}
    assert set(got) == set(truth), (tag, "missing", sorted(set(truth) - set(got))[:3], "extra", sorted(set(got) - set(truth))[:3])
    for mid, m in truth.items():
        want_sender = OWNER if m["owner"] else m["sender"]
        assert tuple(got[mid][1:]) == (m["chat"], want_sender, m["name"], m["owner"], m["body"], float(m["ts"])), (tag, mid)

    # 3: the counters add up
    c = ing.counters
    assert c["events_received"] == exp["events"], (tag, dict(c), dict(exp))
    assert c["dropped_unapproved"] == exp["unapproved"], (tag, dict(c), dict(exp))
    assert c["rejected_shape"] == exp["rejected"] and c["ignored_event"] == exp["ignored"] and c["status_events"] == exp["status"], (tag, dict(c))
    assert c["stored"] + c["duplicate"] == exp["approved_ok"], (tag, dict(c))
    assert c["stored"] + c["backfill_stored"] == len(truth), (tag, dict(c))
    stats["events"] += c["events_received"]
    stats["duplicates"] += c["duplicate"] + c["backfill_duplicate"]
    stats["dropped_unapproved"] += c["dropped_unapproved"]
    stats["stored"] += len(truth)

    # 5: replaying everything that was ever said changes nothing
    digest = "select md5(string_agg(m::text, '' order by msg_id)) from messages m"
    before = admin.execute(digest).fetchone()[0]
    for m in w.msgs:
        ing.handle_event(w.event(m, "message.any"))
    assert admin.execute(digest).fetchone()[0] == before, tag

    # 6: the questions against the oracle's labels
    waiting = {m["id"] for m in truth.values()
               if not m["owner"] and (m["is_q"] or m["is_req"]) and m["addr_owner"]
               and not any(x["chat"] == m["chat"] and x["owner"] and x["ts"] > m["ts"] for x in truth.values())}
    r = brain.who_is_waiting_on_me(days=3650)
    assert {x["id"] for p in r["people"] for x in p["messages"]} == waiting, (tag, "waiting")
    since_ts = rng.randint(T0, w.end)
    miss = brain.what_did_i_miss(datetime.fromtimestamp(since_ts, tz=timezone.utc).isoformat(), limit=0)
    assert {x["id"] for x in miss["messages"]} == {m["id"] for m in truth.values() if not m["owner"] and m["ts"] >= since_ts}, (tag, "miss")
    term = rng.choice(NOUNS)
    hits = brain.search_project(term, limit=1000)
    assert {h["id"] for h in hits["hits"]} == {m["id"] for m in truth.values() if term in re.findall(r"[a-z0-9]+", m["body"].lower())}, (tag, "search")
    needs = brain.needs_attention(days=3650)
    assert waiting <= {i["message"]["id"] for i in needs["items"]}, (tag, "needs attention")
    stats["answers_checked"] += 4
    ing.close()


def test_seeded_random_worlds_hold_every_invariant(env):
    stats = Counter()
    with db.connect(env.admin_dsn, env.schema) as admin:
        for seed in range(WORLDS):
            run_world(seed, env, admin, stats)
    print("RANDOM WORLDS: %d worlds (%d with a disconnect), %d delivered events, %d duplicate deliveries absorbed, %d unapproved deliveries "
          "dropped, %d approved messages checked field by field, %d messages recovered by back-fill, %d answers checked against the oracle"
          % (WORLDS, stats["disconnect_worlds"], stats["events"], stats["duplicates"], stats["dropped_unapproved"], stats["stored"],
             stats["backfilled"], stats["answers_checked"]))
    assert stats["disconnect_worlds"] > WORLDS * 0.6 and stats["dropped_unapproved"] > 0 and stats["backfilled"] > 0
