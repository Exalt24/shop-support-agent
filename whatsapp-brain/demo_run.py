"""The milestone one demo, end to end, on real sockets: a WAHA stand-in, the receiver, PostgreSQL 17, and the MCP server asked through the
official MCP client over streamable HTTP with a bearer token (the ChatGPT side) and over stdio (the Claude side).

    python whatsapp-brain/demo_run.py > docs/test-runs/<date>-whatsapp-brain-demo.txt

Needs the Postgres from tests/conftest.py. Every person, group and project below is invented. The script ends with a list of checks and exits 1
if any of them fails, so the saved output is also a pass or fail.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import anyio
import httpx
import httpx2

sys.path.insert(0, str(Path(__file__).resolve().parent))

from mcp import Client                                                              # noqa: E402
from mcp.client.stdio import StdioServerParameters                                  # noqa: E402
from mcp.client.streamable_http import streamable_http_client                       # noqa: E402

from wabrain import db, mcp_server                                                  # noqa: E402
from wabrain.backfill import Backfiller, WahaReader                                # noqa: E402
from wabrain.brain import Brain                                                     # noqa: E402
from wabrain.config import Settings                                                 # noqa: E402
from wabrain.ingest import Ingest                                                   # noqa: E402
from wabrain.servers import ServerThread, free_port                                # noqa: E402
from wabrain.waha_standin import StandIn, World                                     # noqa: E402
from wabrain.watchdog import Watchdog                                               # noqa: E402
from wabrain.webhook import create_app                                              # noqa: E402

ADMIN_DSN = os.environ.get("WABRAIN_TEST_DSN", "postgresql://postgres:localsuper@localhost:54941/wabrain")
READER_PASSWORD = "reader-demo-password"
TOKEN = "demo-bearer-" + uuid.uuid4().hex
HMAC_KEY = "demo-hmac-key"
OWNER = "639000000001@c.us"
MAYA, LUIS, NINA = "639000000002@c.us", "639000000003@c.us", "639000000004@c.us"
OPS, DESIGN, FAMILY = "120363000000000001@g.us", "120363000000000002@g.us", "120363000000000003@g.us"
SCHEMA = "demo_" + uuid.uuid4().hex[:8]
CHECKS: list[tuple[str, bool]] = []


def say(line: str = "") -> None:
    print(line, flush=True)


def check(label: str, ok: bool) -> None:
    CHECKS.append((label, bool(ok)))
    say("  [%s] %s" % ("PASS" if ok else "FAIL", label))


def wait_until(fn, timeout=30.0, what="condition"):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.05)
    raise SystemExit("timed out waiting for " + what)


class Clock:
    def __init__(self, t: float):
        self.t = t

    def __call__(self) -> float:
        return self.t


class Asker:
    """One MCP client session per question over streamable HTTP with the bearer header, the way a remote connector reaches the server."""

    def __init__(self, url: str):
        self.url = url

    def ask(self, tool: str, args: dict | None = None):
        async def go():
            async with httpx2.AsyncClient(headers={"Authorization": "Bearer " + TOKEN}, timeout=30) as http:
                async with Client(streamable_http_client(self.url + "/mcp", http_client=http, terminate_on_close=False)) as c:
                    return await c.call_tool(tool, args or {})
        return anyio.run(go)


def five_questions(asker: Asker, label: str) -> dict:
    say("\n" + "=" * 78 + "\n" + label + "\n" + "=" * 78)
    out = {}
    for tool, args in (("what_did_i_miss", {"since": "12h"}), ("who_is_waiting_on_me", {}), ("open_tasks", {}),
                       ("search_project", {"term": "quote"}), ("needs_attention", {})):
        r = asker.ask(tool, args)
        out[tool] = r
        say("\n> %s %s" % (tool, json.dumps(args) if args else ""))
        say(r.content[0].text)
    return out


def main() -> int:
    logging.disable(logging.INFO)                    # the http client libraries log every request; the saved run is about the answers
    now = time.time()
    day = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%d")
    say("whatsapp-brain demo run, %s (UTC), schema %s" % (day, SCHEMA))
    say("Stand-in WAHA (WEBJS shapes from docs/vendor-contract/waha-*.txt) -> receiver -> PostgreSQL 17 -> MCP server (HTTP bearer and stdio).")
    say("Approved chats: Ops Crew, Design Team. Not approved: Family Chat. People and projects are invented.")

    db.migrate(ADMIN_DSN, SCHEMA, READER_PASSWORD)
    approved = {OPS: "Ops Crew", DESIGN: "Design Team"}
    settings = Settings(dsn=ADMIN_DSN, reader_dsn=db.reader_dsn(ADMIN_DSN, READER_PASSWORD), schema=SCHEMA, hmac_key=HMAC_KEY, approved=approved,
                        owner_ids=(OWNER,), owner_aliases=("Marco",), owner_tz="Asia/Manila", mcp_token=TOKEN)
    clock = Clock(now - 4 * 3600)                    # the demo's own clock, so the story spans hours while the run takes seconds
    ingest = Ingest(ADMIN_DSN, approved, schema=SCHEMA, clock=clock)
    world = World(me_id=OWNER, me_name="Marco Villanueva")
    for chat, name in {**approved, FAMILY: "Family Chat"}.items():
        world.add_chat(chat, name)
    standin = StandIn(world, "", HMAC_KEY, api_key="demo-waha-key", retry_delay=0.05, clock=clock)
    port = free_port()
    waha = WahaReader("http://127.0.0.1:%d" % port, "demo-waha-key", session="default")
    backfiller = Backfiller(ingest, waha)
    receiver = ServerThread(create_app(ingest, backfiller, HMAC_KEY, catchup_on_start=False)).start()
    standin.hook_url = receiver.url + "/webhook/waha"
    brain = Brain(settings, clock=clock)
    dog = Watchdog(ingest, waha, backfiller, interval=0.4, clock=clock)
    mcp_http = ServerThread(mcp_server.build_http_app(mcp_server.build_server(brain), TOKEN)).start()
    asker = Asker(mcp_http.url)

    def state():
        with db.connect(ADMIN_DSN, SCHEMA) as c:
            r = c.execute("select status from session_state where session = 'default'").fetchone()
            return r[0] if r else None

    try:
        standin.start(port=port)
        wait_until(lambda: state() == "WORKING", what="WORKING")
        dog.start()

        say("\n--- step 1: three messages from two approved groups and one from the unapproved Family Chat ---")
        t = clock.t
        for at, chat, who, name, text in (
                (t + 60, OPS, MAYA, "Maya Santos", "Marco, can you confirm the Harbour Street roof quote today?"),
                (t + 1800, DESIGN, LUIS, "Luis Reyes", "Logo v2 is in the shared folder. Please review before Friday."),
                (t + 3600, OPS, NINA, "Nina Cruz", "todo: book the site visit for the Pasig warehouse"),
                (t + 5400, FAMILY, MAYA, "Maya Santos", "Surprise party menu: lechon for Sunday dinner")):
            clock.t = at
            standin.say(chat, who, name, text, at)
        wait_until(lambda: len(_stored(ingest)) == 3, what="ingest")
        wait_until(lambda: ingest.counters["dropped_unapproved"] >= 2, what="unapproved dropped")
        first = five_questions(asker, "STEP 1 ANSWERS: session WORKING, no gap")
        check("every answer opens with DATA CURRENT", all(r.content[0].text.startswith("DATA CURRENT") for r in first.values()))
        miss = first["what_did_i_miss"].content[0].text
        check("the three approved messages appear with sender and time", all(s in miss for s in (
            "Maya Santos] Marco, can you confirm the Harbour Street roof quote today?", "Luis Reyes] Logo v2 is in the shared folder",
            "Nina Cruz] todo: book the site visit")))
        check("the Family Chat message appears in no answer", not any("lechon" in r.content[0].text or "Surprise party" in r.content[0].text
                                                                       for r in first.values()))
        check("the Harbour Street request is listed as waiting on the owner", "Maya Santos is waiting on you" in first["who_is_waiting_on_me"].content[0].text)

        say("\n--- step 2: kill the stand-in (the WhatsApp bridge goes down), then two more messages are sent while it is down ---")
        clock.t += 600
        standin.stop()
        clock.t += 600
        world.say(DESIGN, LUIS, "Luis Reyes", "Client approved the logo, sending invoices tomorrow", clock.t)
        clock.t += 300
        world.say(OPS, MAYA, "Maya Santos", "Marco, are you coming to the Pasig warehouse visit on Thursday?", clock.t)
        clock.t += 300
        say("(the two messages exist in WhatsApp; the stand-in was killed, so it sent no status event; the watchdog's read-only probe of")
        say("GET /api/sessions/default is what notices, within a second here)")
        wait_until(lambda: state() == "UNREACHABLE", what="the watchdog to notice the outage")
        stale = five_questions(asker, "STEP 2 ANSWERS: the bridge is down; every answer must say it may be missing messages")
        check("every answer opens with DATA STALE and names the session state", all(
            r.content[0].text.startswith("DATA STALE: the WhatsApp session is UNREACHABLE") for r in stale.values()))
        check("every answer carries stale = true in its structured freshness", all(r.structured_content["freshness"]["stale"] for r in stale.values()))
        check("the two messages sent while down are not in the database yet", len(_stored(ingest)) == 3)

        say("\n--- step 3: reconnect; the receiver back-fills the gap through the REST list and answers current again ---")
        standin.start(port=port)
        wait_until(lambda: state() == "WORKING", what="WORKING again")
        wait_until(lambda: len(_stored(ingest)) == 5, what="back-fill")
        wait_until(lambda: _open_gaps() == 0, what="gap closed")
        after = five_questions(asker, "STEP 3 ANSWERS: reconnected and back-filled")
        miss = after["what_did_i_miss"].content[0].text
        check("after reconnect every answer is DATA CURRENT", all(r.content[0].text.startswith("DATA CURRENT") for r in after.values()))
        check("both messages sent while down are now present with sender and time",
              "Luis Reyes] Client approved the logo" in miss and "Maya Santos] Marco, are you coming to the Pasig warehouse visit" in miss)
        ids = _stored(ingest)
        check("no message was stored twice (5 distinct ids, 5 rows)", len(ids) == 5 and len(set(ids)) == 5)

        say("\n--- step 4: the unapproved chat and the no-reply guarantee ---")
        with db.connect(ADMIN_DSN, SCHEMA) as c:
            n_family = c.execute("select count(*) from messages where chat_id = %s", (FAMILY,)).fetchone()[0]
            n_all = c.execute("select count(*) from messages").fetchone()[0]
        say("rows stored for Family Chat: %d of %d total rows" % (n_family, n_all))
        stats = httpx.get(receiver.url + "/stats").json()
        say("receiver counters: " + json.dumps(stats, sort_keys=True))
        search = asker.ask("search_project", {"term": "lechon"})
        say("\n> search_project {\"term\": \"lechon\"}")
        say(search.content[0].text)
        check("zero rows stored for the unapproved chat", n_family == 0)
        check("the unapproved deliveries were counted as dropped", stats.get("dropped_unapproved", 0) >= 2)
        check("searching for the unapproved chat's words finds nothing", search.structured_content["hit_count"] == 0)
        check("the stand-in was never asked to send anything (sent attempts: 0)", standin.sent_attempts == [])

        say("\n--- step 5: the same question over stdio, the way Claude Code starts the server ---")
        root = str(Path(__file__).resolve().parent)
        params = StdioServerParameters(command=sys.executable, args=["-m", "wabrain.mcp_server", "stdio"], cwd=root, env={
            **os.environ, "WABRAIN_READER_DSN": settings.reader_dsn, "WABRAIN_SCHEMA": SCHEMA, "WABRAIN_OWNER_IDS": OWNER,
            "WABRAIN_OWNER_ALIASES": "Marco", "WABRAIN_OWNER_TZ": "Asia/Manila", "PYTHONPATH": root})

        async def over_stdio():
            async with Client(params) as c:
                return await c.call_tool("needs_attention", {})
        r = anyio.run(over_stdio)
        say("> needs_attention (stdio)")
        say(r.content[0].text)
        check("the stdio server answers with the same freshness line", r.content[0].text.startswith("DATA CURRENT"))
    finally:
        dog.stop()
        waha.close()
        mcp_http.stop()
        receiver.stop()
        standin.stop()
        ingest.close()
        db.drop_schema(ADMIN_DSN, SCHEMA)

    failed = [label for label, ok in CHECKS if not ok]
    say("\nchecks: %d, passed %d, failed %d" % (len(CHECKS), len(CHECKS) - len(failed), len(failed)))
    return 1 if failed else 0


def _stored(ingest: Ingest) -> list[str]:
    with db.connect(ADMIN_DSN, SCHEMA) as c:
        return [r[0] for r in c.execute("select msg_id from messages order by sent_at").fetchall()]


def _open_gaps() -> int:
    with db.connect(ADMIN_DSN, SCHEMA) as c:
        return c.execute("select count(*) from gaps where backfilled_at is null").fetchone()[0]


if __name__ == "__main__":
    raise SystemExit(main())
