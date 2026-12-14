"""Shared builders for the whatsapp-brain tests. Invented people and invented groups only."""
from __future__ import annotations

import time
from datetime import datetime, timezone

from wabrain.backfill import Backfiller, WahaReader
from wabrain.brain import Brain
from wabrain.ingest import Ingest
from wabrain.servers import ServerThread, free_port
from wabrain.waha_standin import StandIn, World
from wabrain.webhook import create_app

OPS = "120363000000000001@g.us"
DESIGN = "120363000000000002@g.us"
FAMILY = "120363000000000003@g.us"          # never approved in any test
OWNER = "639000000001@c.us"
MAYA = "639000000002@c.us"
LUIS = "639000000003@c.us"
NINA = "639000000004@c.us"
APPROVED = {OPS: "Ops Crew", DESIGN: "Design Team"}
HMAC_KEY = "test-hmac-key"


def epoch(y, mo, d, h=0, mi=0, s=0) -> int:
    return int(datetime(y, mo, d, h, mi, s, tzinfo=timezone.utc).timestamp())


class FakeClock:
    def __init__(self, t: float):
        self.t = t

    def __call__(self) -> float:
        return self.t


def group_message(chat, sender_id, name, body, ts, msg_id="M1", *, from_me=False, me=OWNER) -> dict:
    """A webhook `message` event for a group, in the documented envelope."""
    mid = "%s_%s_%s%s" % ("true" if from_me else "false", chat, msg_id, "" if from_me else "_" + sender_id)
    payload = {"id": mid, "timestamp": ts, "from": me if from_me else chat, "fromMe": from_me, "to": chat if from_me else me,
               "body": body, "hasMedia": False, "ack": 1, "_data": {"notifyName": name}}
    if not from_me:
        payload["participant"] = sender_id
    return {"id": "evt_" + msg_id, "timestamp": ts * 1000, "event": "message", "session": "default", "me": {"id": me, "pushName": "Owner"},
            "payload": payload, "engine": "WEBJS"}


def status_event(status: str, at_s: float, session="default") -> dict:
    return {"id": "evt_s", "timestamp": int(at_s * 1000), "event": "session.status", "session": session,
            "payload": {"status": status, "statuses": [], "data": None}, "engine": "WEBJS"}


def wait_until(fn, timeout=15.0, every=0.05, what="condition"):
    end = time.time() + timeout
    while time.time() < end:
        value = fn()
        if value:
            return value
        time.sleep(every)
    raise AssertionError("timed out waiting for %s" % what)


def rows(env, sql, params=None):
    with env.admin() as c:
        return c.execute(sql, params).fetchall()


class Stack:
    """The receiver and the stand-in on real sockets, a Brain on the reader role, and the world behind them."""

    def __init__(self, env, *, approved=None, order="desc", page_limit=100, catchup=False, initial_days=0, clock=None, api_key="k-test"):
        self.env = env
        self.clock = clock or FakeClock(float(epoch(2026, 12, 14, 8, 0)))
        self.approved = dict(APPROVED if approved is None else approved)
        self.settings = env.settings(approved=self.approved, waha_api_key=api_key)
        self.ingest = Ingest(env.admin_dsn, self.approved, schema=env.schema, clock=self.clock)
        self.world = World(me_id=OWNER, me_name="Owner")
        for chat, label in {**APPROVED, FAMILY: "Family"}.items():
            self.world.add_chat(chat, label)
        self.standin = StandIn(self.world, "", HMAC_KEY, api_key=api_key, order=order, clock=self.clock)
        self.waha = WahaReader("http://127.0.0.1:1", api_key, session="default")
        self.backfiller = Backfiller(self.ingest, self.waha, page_limit=page_limit)
        self.receiver = ServerThread(create_app(self.ingest, self.backfiller, HMAC_KEY, catchup_on_start=catchup, initial_days=initial_days))
        self.brain = Brain(self.settings, clock=self.clock)
        self.page_limit = page_limit
        self.order = order

    def up(self) -> "Stack":
        self.receiver.start()
        self.standin.hook_url = self.receiver.url + "/webhook/waha"
        self._port = free_port()                      # the same port every time, so the reader finds the stand-in again after a restart
        self.waha.close()
        self.waha = WahaReader("http://127.0.0.1:%d" % self._port, self.standin.api_key, session="default")
        self.backfiller.waha = self.waha
        self.standin.start(port=self._port)
        wait_until(lambda: self.state() == "WORKING", what="session WORKING")
        return self

    def kill_standin(self) -> None:
        self.standin.stop()

    def restart_standin(self) -> None:
        self.standin.start(port=self._port)

    def state(self):
        r = rows(self.env, "select status from session_state where session = 'default'")
        return r[0][0] if r else None

    def stored_ids(self):
        return {r[0] for r in rows(self.env, "select msg_id from messages")}

    def down(self) -> None:
        self.waha.close()
        self.standin.stop()
        self.receiver.stop()
        self.ingest.close()
