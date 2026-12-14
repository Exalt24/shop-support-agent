"""The stand-in against the saved WAHA pages, and the receiver against the stand-in. Each test names the page line it pins."""
import hashlib
import hmac
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from wb_helpers import APPROVED, FAMILY, HMAC_KEY, MAYA, OPS, OWNER, Stack, epoch, group_message, rows, status_event, wait_until
from wabrain.ingest import Ingest
from wabrain.waha_standin import StandIn, World
from wabrain.waha_standin import sign as standin_sign
from wabrain.webhook import create_app, sign, signature_ok

T = epoch(2026, 12, 14, 1, 30)

# waha-events.txt, "HMAC authentication": the page's own worked example.
DOC_BODY = b'{"event":"message","session":"default","engine":"WEBJS"}'
DOC_KEY = "my-secret-key"
DOC_HMAC = "208f8a55dde9e05519e898b10b89bf0d0b3b0fdf11fdbf09b6b90476301b98d8097c462b2b17a6ce93b6b47a136cf2e78a33a63f6752c2c1631777076153fa89"


def test_the_signature_matches_the_worked_example_on_the_waha_page():
    assert sign(DOC_KEY, DOC_BODY) == DOC_HMAC
    assert standin_sign(DOC_KEY, DOC_BODY) == DOC_HMAC                         # the stand-in has its own copy of the algorithm
    assert signature_ok(DOC_KEY, DOC_BODY, DOC_HMAC) and signature_ok(DOC_KEY, DOC_BODY, DOC_HMAC.upper())
    assert not signature_ok(DOC_KEY, DOC_BODY + b" ", DOC_HMAC)
    assert not signature_ok("other-key", DOC_BODY, DOC_HMAC)
    assert not signature_ok(DOC_KEY, DOC_BODY, None) and not signature_ok(DOC_KEY, DOC_BODY, "")


@pytest.fixture
def receiver(env):
    ing = Ingest(env.admin_dsn, APPROVED, schema=env.schema)
    app = create_app(ing, None, HMAC_KEY)
    with TestClient(app) as client:
        yield client, ing
    ing.close()


def post(client, event, key=HMAC_KEY, **headers):
    body = json.dumps(event).encode()
    h = {"X-Webhook-Hmac": sign(key, body), "X-Webhook-Hmac-Algorithm": "sha512", **headers}
    return client.post("/webhook/waha", content=body, headers=h)


def test_a_signed_event_is_accepted_and_stored(receiver, env):
    client, _ = receiver
    assert post(client, group_message(OPS, MAYA, "Maya", "hello", T, "W1")).status_code == 200
    assert rows(env, "select count(*) from messages")[0][0] == 1


def test_a_missing_wrong_or_unsigned_signature_is_401_and_nothing_is_parsed_or_stored(receiver, env):
    client, ing = receiver
    ev = json.dumps(group_message(OPS, MAYA, "Maya", "hello", T, "W2")).encode()
    assert client.post("/webhook/waha", content=ev).status_code == 401
    assert client.post("/webhook/waha", content=ev, headers={"X-Webhook-Hmac": "00" * 64}).status_code == 401
    assert post(client, group_message(OPS, MAYA, "Maya", "hello", T, "W3"), key="wrong-key").status_code == 401
    assert rows(env, "select count(*) from messages")[0][0] == 0
    assert ing.counters["rejected_signature"] == 3 and ing.counters["events_received"] == 0


def test_a_signed_body_that_is_not_json_is_400(receiver):
    client, _ = receiver
    body = b"not json"
    assert client.post("/webhook/waha", content=body, headers={"X-Webhook-Hmac": sign(HMAC_KEY, body)}).status_code == 400


def test_the_receiver_refuses_to_start_without_a_key(env):
    with pytest.raises(ValueError):
        create_app(Ingest(env.admin_dsn, APPROVED, schema=env.schema), None, "")


def test_the_receiver_has_three_routes_and_none_of_them_sends(receiver):
    client, _ = receiver
    routes = {(m, r.path) for r in client.app.routes for m in getattr(r, "methods", ()) if m not in ("HEAD", "OPTIONS")}
    assert routes == {("POST", "/webhook/waha"), ("GET", "/health"), ("GET", "/stats")}


def test_stats_shows_the_unapproved_counter(receiver):
    client, _ = receiver
    post(client, group_message(FAMILY, MAYA, "Maya", "private", T, "W4"))
    post(client, group_message(FAMILY, MAYA, "Maya", "private too", T + 1, "W5"))
    assert client.get("/stats").json()["dropped_unapproved"] == 2


# ---- the stand-in against the saved pages -----------------------------------------------------------------------------
@pytest.fixture
def stack(env):
    s = Stack(env).up()
    yield s
    s.down()


def test_delivered_events_follow_the_documented_envelope_headers_and_signature(stack):
    stack.standin.say(OPS, MAYA, "Maya Santos", "Quote is ready", T, msg_id="E1")
    sent = [d for d in stack.standin.deliveries if d["event"] == "message"]
    assert sent and sent[0]["status"] == 200
    body = json.dumps(stack.standin._envelope("message", stack.world.history(OPS)[0]), separators=(",", ":")).encode()
    env_ = json.loads(body)
    assert set(env_) >= {"id", "timestamp", "event", "session", "me", "payload", "engine", "environment"}      # waha-events.txt "Event Payload"
    assert env_["id"].startswith("evt_") and isinstance(env_["timestamp"], int) and env_["timestamp"] > 10**12   # milliseconds
    p = env_["payload"]
    assert p["from"] == OPS and p["participant"] == MAYA and p["fromMe"] is False and isinstance(p["timestamp"], int) and p["timestamp"] < 10**11
    assert p["body"] == "Quote is ready" and p["id"].startswith("false_%s_" % OPS)


def test_one_incoming_message_arrives_as_message_and_message_any_and_is_stored_once(stack):
    stack.standin.say(OPS, MAYA, "Maya", "hi", T, msg_id="E2")
    kinds = sorted(d["event"] for d in stack.standin.deliveries if "E2" in (d.get("id") or ""))
    assert kinds == ["message", "message.any"]
    assert rows(stack.env, "select count(*) from messages")[0][0] == 1


def test_our_own_message_arrives_only_as_message_any(stack):
    stack.standin.say(OPS, OWNER, "Owner", "On it", T, msg_id="E3", from_me=True)
    kinds = [d["event"] for d in stack.standin.deliveries if "E3" in (d.get("id") or "")]
    assert kinds == ["message.any"]
    assert rows(stack.env, "select from_me from messages")[0][0] is True


def test_start_up_goes_through_starting_then_working(stack):
    assert [s["status"] for s in stack.standin.statuses] == ["STARTING", "WORKING"]
    assert [r[0] for r in rows(stack.env, "select status from session_events order by id")] == ["STARTING", "WORKING"]


def test_the_rest_list_filters_pages_and_orders_either_way(stack):
    for i in range(7):
        stack.standin.say(OPS, MAYA, "Maya", "m%d" % i, T + i * 10, msg_id="L%d" % i)
    h = {"X-Api-Key": "k-test"}
    base = stack.standin.url + "/api/default/chats/%s/messages" % OPS.replace("@", "%40")
    got = httpx.get(base, params={"limit": 3, "offset": 0}, headers=h).json()
    assert [m["body"] for m in got] == ["m6", "m5", "m4"]                                           # newest first (a stand-in choice)
    got = httpx.get(base, params={"limit": 3, "offset": 6}, headers=h).json()
    assert [m["body"] for m in got] == ["m0"]
    got = httpx.get(base, params={"limit": 10, "filter.timestamp.gte": T + 30, "filter.timestamp.lte": T + 50}, headers=h).json()
    assert sorted(m["body"] for m in got) == ["m3", "m4", "m5"]
    assert httpx.get(base, params={"limit": 10, "filter.fromMe": "true"}, headers=h).json() == []
    stack.standin.order = "asc"
    assert [m["body"] for m in httpx.get(base, params={"limit": 2}, headers=h).json()] == ["m0", "m1"]


def test_the_api_key_is_required_on_every_api_call(stack):
    base = stack.standin.url
    assert httpx.get(base + "/api/default/chats/%s/messages" % OPS).status_code == 401
    assert httpx.get(base + "/api/sessions/default").status_code == 401
    assert httpx.get(base + "/api/sessions/default", headers={"X-Api-Key": "k-test"}).json()["status"] == "WORKING"


def test_the_rest_list_is_refused_while_the_session_is_not_working(stack):
    stack.standin.set_status("FAILED")
    r = httpx.get(stack.standin.url + "/api/default/chats/%s/messages" % OPS, headers={"X-Api-Key": "k-test"})
    assert r.status_code == 422


def test_nothing_in_the_whole_stack_calls_a_send_endpoint(stack):
    for i in range(5):
        stack.standin.say(OPS, MAYA, "Maya", "ping %d" % i, T + i, msg_id="N%d" % i)
    stack.standin.set_status("FAILED")
    stack.standin.set_status("WORKING")
    wait_until(lambda: not rows(stack.env, "select 1 from gaps where backfilled_at is null"), what="backfill")
    assert stack.standin.sent_attempts == []
