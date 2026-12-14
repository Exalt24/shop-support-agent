"""No automated replies, ever: no send endpoint, no send call, and a database role that cannot write."""
import re
from pathlib import Path

import psycopg
import pytest

from wb_helpers import OPS, MAYA
from wabrain import db
from wabrain.brain import Brain

PKG = Path(__file__).resolve().parent.parent / "wabrain"
INSERT = ("insert into messages (msg_id, chat_id, from_me, body, ts_raw, sent_at, source) "
          "values ('w1', %s, false, 'x', 1, to_timestamp(1), 'webhook')")


def test_the_reader_role_is_refused_a_write_even_with_read_only_switched_off(env):
    with db.connect(env.reader_dsn, env.schema, read_only=False) as c:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute(INSERT, (OPS,))
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("delete from messages")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("update messages set body = 'x'")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("truncate messages")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("create table sneaky (x int)")
    assert c.closed


def test_the_migrate_command_creates_the_tables_and_a_reader_that_can_only_select(env):
    import os
    import subprocess
    import sys
    schema = "m_" + env.schema
    child = {**os.environ, "WABRAIN_DSN": env.admin_dsn, "WABRAIN_SCHEMA": schema, "WABRAIN_READER_PASSWORD": "reader-test-password",
             "PYTHONPATH": str(PKG.parent)}
    try:
        p = subprocess.run([sys.executable, "-m", "wabrain.db", "migrate"], env=child, cwd=PKG.parent, capture_output=True, text=True,
                           encoding="utf-8", timeout=60)
        assert p.returncode == 0 and "read only role" in p.stdout
        with db.connect(env.reader_dsn, schema, read_only=False) as c:
            assert c.execute("select count(*) from messages").fetchone()[0] == 0
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                c.execute(INSERT, (OPS,))
        bad = subprocess.run([sys.executable, "-m", "wabrain.db", "migrate"], env={k: v for k, v in child.items() if k != "WABRAIN_READER_PASSWORD"},
                             cwd=PKG.parent, capture_output=True, text=True, encoding="utf-8", timeout=60)
        assert bad.returncode == 2 and "usage" in bad.stderr
    finally:
        db.drop_schema(env.admin_dsn, schema)


def test_a_read_only_connection_refuses_a_write_even_for_a_role_that_could_write(env):
    with db.connect(env.admin_dsn, env.schema, read_only=True) as c:
        assert c.execute("show default_transaction_read_only").fetchone()[0] == "on"
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            c.execute(INSERT, (OPS,))


def test_the_brain_reads_only_over_read_only_connections_as_the_reader_role(env, monkeypatch):
    brain = Brain(env.settings(approved={OPS: "Ops"}))
    seen = []
    real = db.connect

    def spy(dsn, schema="", read_only=False):
        seen.append((dsn, read_only))
        return real(dsn, schema, read_only)
    monkeypatch.setattr(db, "connect", spy)
    brain.what_did_i_miss("today")
    brain.search_project("x")
    assert len(seen) >= 4 and all(ro for _, ro in seen) and all("wabrain_reader" in dsn for dsn, _ in seen)


def test_the_database_is_unchanged_after_every_tool_has_run(env):
    from test_brain import NOW, Seed
    s = Seed(env)
    s.say(OPS, MAYA, "Marco can you reply?", NOW - 600)
    digest = "select md5(string_agg(t::text, '' order by t.ctid::text)) from %s t"
    tables = ("messages", "gaps", "session_state", "session_events", "approved_chats")
    with env.admin() as c:
        before = [c.execute(digest % t).fetchone()[0] for t in tables]
    first_id = s.brain.search_project("reply")["hits"][0]["id"]
    for call in (lambda: s.brain.what_did_i_miss("3650d"), lambda: s.brain.who_is_waiting_on_me(), lambda: s.brain.open_tasks(),
                 lambda: s.brain.search_project("reply"), lambda: s.brain.needs_attention(), lambda: s.brain.fetch_message(first_id)):
        call()
    with env.admin() as c:
        assert [c.execute(digest % t).fetchone()[0] for t in tables] == before
    s.ing.close()


SOURCES = {p.name: p.read_text(encoding="utf-8") for p in PKG.glob("*.py")}


def test_no_module_outside_the_stand_in_makes_a_post_put_patch_or_delete_http_call():
    # an outgoing http call goes through httpx, a client object or requests; `@app.post(` is the receiver's own inbound route
    pattern = re.compile(r"(httpx2?|_http|client|requests|session)\.(post|put|patch|delete|request|stream|send)\s*\(")
    for name, text in SOURCES.items():
        if name == "waha_standin.py":
            continue                                   # the stand-in plays WAHA and posts webhooks to the receiver; it is not the product
        stripped = re.sub(r'"""[\s\S]*?"""', "", text)
        assert not pattern.search(stripped), "%s makes a non read http call" % name


def test_no_module_names_a_waha_send_endpoint():
    words = ("sendText", "sendImage", "sendFile", "sendSeen", "sendVoice", "sendVideo", "startTyping", "sendLocation", "sendPoll", "/api/send",
             "sendReaction", "forwardMessage")
    for name, text in SOURCES.items():
        if name == "waha_standin.py":
            continue
        code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
        code = re.sub(r'"""[\s\S]*?"""', "", code)
        for w in words:
            assert w not in code, "%s mentions %s" % (name, w)


def test_the_only_waha_calls_in_the_product_are_the_documented_messages_read_and_session_status_read():
    text = SOURCES["backfill.py"]
    assert text.count("self._http.get(") == 2 and "/chats/%s/messages" in text and '"/api/sessions/%s"' in text
    assert len(re.findall(r"self\._http\.(get|post|put|patch|delete|request|send|stream)\(", text)) == 2
    assert "self._http.post" not in text and "self._http.delete" not in text


def test_the_receiver_exposes_no_route_that_could_carry_an_outgoing_message():
    text = SOURCES["webhook.py"]
    assert re.findall(r"@app\.(get|post|put|delete|patch)\(\"([^\"]+)\"", text) == [("post", "/webhook/waha"), ("get", "/health"), ("get", "/stats")]
