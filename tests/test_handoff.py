"""An escalated turn opens a staff ticket through the server: Notion row, Discord message, button clicks, and the WhatsApp route."""
import hashlib
import hmac
import json

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

import serve
from agent.core import Result, SupportAgent
from agent.handoff import Handoffs, handoffs_from_env, ticket_id
from agent.discord_handoff import DiscordHandoff, InteractionDesk
from agent.notion_log import NotionTicketLog


class Response:
    def __init__(self, body, status=200):
        self.status_code, self._body, self.headers = status, body, {}

    def json(self):
        return self._body


class Wire:
    """Notion and Discord as one transport: keeps every write, answers a query with what was created."""

    def __init__(self, down=()):
        self.calls, self.rows, self.down = [], {}, down

    def request(self, method, url, *, headers=None, params=None, body=None):
        self.calls.append((method, url, body))
        if any(part in url for part in self.down):
            return Response({}, 401)
        if url.endswith("/query"):
            tid = body["filter"]["title"]["equals"]
            return Response({"results": [{"id": self.rows[tid]}] if tid in self.rows else []})
        if url.endswith("/pages"):
            tid = body["properties"]["Ticket"]["title"][0]["text"]["content"]
            self.rows[tid] = "page-%d" % (len(self.rows) + 1)
            return Response({"id": self.rows[tid]})
        return Response({"id": "message-1"})


class Escalates(SupportAgent):
    def __init__(self, handoff, action="escalated"):
        super().__init__(None, None, [], handoff=handoff)
        self.action = action

    def _run(self, message, email, conversation_id=None):
        return Result(action=self.action, reply="holding", intent="other",
                      escalation_reason="legal threat" if self.action == "escalated" else None)


def build(wire, audit, desk=None):
    jobs = []
    handoffs = Handoffs(NotionTicketLog("t", "ds", wire), DiscordHandoff("t", "c", wire), desk, audit.append, run=jobs.append)
    return handoffs, jobs


def run_all(jobs):
    while jobs:
        jobs.pop(0)()


def test_an_escalated_request_opens_one_row_and_one_message_and_a_repeat_opens_nothing_more():
    wire, audit = Wire(), []
    handoffs, jobs = build(wire, audit)
    client = TestClient(serve.create_app(lambda: Escalates(handoffs), api_key="", handoffs=handoffs))
    for _ in range(2):
        out = client.post("/support", json={"message": "I will sue", "email": "kim@example.com", "conversation_id": "c1"}).json()
        assert out["action"] == "escalated"
        run_all(jobs)
    tid = ticket_id("c1", "I will sue")
    assert list(wire.rows) == [tid]
    assert sum(url.endswith("/messages") for _, url, _ in wire.calls) == 1
    assert "kim@example.com" not in json.dumps(wire.calls) and "I will sue" not in json.dumps(wire.calls)


def test_an_answered_request_opens_no_ticket_and_one_destination_down_does_not_stop_the_other():
    wire, audit = Wire(down=("notion",)), []
    handoffs, jobs = build(wire, audit)
    assert Escalates(handoffs, "replied").handle("hi", "a@b.co").action == "replied"
    assert jobs == []
    Escalates(handoffs).handle("I will sue", "a@b.co")
    run_all(jobs)
    assert [(a["handoff"], a["status"]) for a in audit] == [("notion", "refused"), ("discord", "posted")]


def test_a_handoff_that_raises_leaves_the_reply_alone():
    def boom(*a):
        raise OSError("down")

    result = Escalates(boom).handle("I will sue", "a@b.co")
    assert result.reply == "holding" and "handoff error: OSError" in result.steps[-1]


def test_a_signed_click_on_the_route_moves_the_notion_row_and_an_unsigned_one_is_refused():
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()
    wire, audit = Wire(), []
    handoffs, jobs = build(wire, audit, InteractionDesk(public))
    client = TestClient(serve.create_app(lambda: Escalates(handoffs), api_key="", handoffs=handoffs))
    client.post("/support", json={"message": "I will sue", "email": "kim@example.com", "conversation_id": "c1"})
    run_all(jobs)
    tid = ticket_id("c1", "I will sue")
    body = json.dumps({"type": 3, "data": {"custom_id": "take:" + tid}, "user": {"id": "7"}}).encode()
    headers = {"X-Signature-Timestamp": "1", "X-Signature-Ed25519": key.sign(b"1" + body).hex()}
    assert client.post("/discord/interactions", content=body).status_code == 401
    answer = client.post("/discord/interactions", content=body, headers=headers)
    assert answer.status_code == 200 and answer.json()["type"] == 7
    run_all(jobs)
    assert wire.calls[-1] == ("PATCH", "https://api.notion.com/v1/pages/page-1", {"properties": {"Status": {"select": {"name": "Taken"}}}})


def test_the_whatsapp_route_appears_only_with_all_four_variables():
    env = {"WHATSAPP_APP_SECRET": "s", "WHATSAPP_VERIFY_TOKEN": "v", "WHATSAPP_PHONE_NUMBER_ID": "1", "WHATSAPP_ACCESS_TOKEN": "t"}
    plain = TestClient(serve.create_app(lambda: None, api_key=""))
    assert plain.get("/whatsapp/webhook").status_code == 404
    client = TestClient(serve.create_app(lambda: None, api_key="", whatsapp_env=env))
    ok = client.get("/whatsapp/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "v", "hub.challenge": "42"})
    assert (ok.status_code, ok.text) == (200, "42")
    assert client.post("/whatsapp/webhook", content=b"{}").status_code == 401
    raw = b'{"entry": []}'
    signed = {"X-Hub-Signature-256": "sha256=" + hmac.new(b"s", raw, hashlib.sha256).hexdigest()}
    assert client.post("/whatsapp/webhook", content=raw, headers=signed).status_code == 200
    with pytest.raises(RuntimeError, match="WHATSAPP_ACCESS_TOKEN"):
        serve.create_app(lambda: None, whatsapp_env={k: v for k, v in env.items() if k != "WHATSAPP_ACCESS_TOKEN"})


def test_the_environment_builds_only_what_is_fully_set():
    assert handoffs_from_env({}) is None
    built = handoffs_from_env({"NOTION_TOKEN": "a", "NOTION_DATA_SOURCE_ID": "b"})
    assert built.notion and not built.discord and not built.desk
    with pytest.raises(RuntimeError, match="DISCORD_CHANNEL_ID"):
        handoffs_from_env({"DISCORD_BOT_TOKEN": "a"})
