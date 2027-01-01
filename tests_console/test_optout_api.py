"""STOP, START and the insurance rules through the console, with the real agent, the real table and row level security.
The model is a stand-in that fails the test if it is called, except where an answer is expected."""
import json

import psycopg
import pytest

from agent.core import SupportAgent, TRIAGE_SYSTEM
from agent.optout import START_REPLY, STOP_REPLY
from agent.rules import INSURANCE, SHOP, rule_set
from console_api import db, engine
from console_api.main import app

from test_api import api, client_for  # noqa: F401  (the fixture)


class Model:
    def __init__(self):
        self.calls = 0

    def complete(self, system, user, *, max_tokens=1800):
        self.calls += 1
        if system == TRIAGE_SYSTEM:
            return json.dumps({"intent": "policy_question"})
        return "You can return items within thirty days."


@pytest.fixture
def real(api):
    api.model = Model()
    app.state.agent_factory = lambda tenant: SupportAgent(api.model, None, [], rules=rule_set(tenant["rules"]))
    return api


def say(c, message, email="lead@x.com", conv=None, store="store-a"):
    body = {"email": email, "message": message, **({"conversation_id": conv} if conv else {})}
    r = c.post("/api/t/%s/chat" % store, json=body)
    assert r.status_code == 200, r.text
    return r.json()


def thread(c, conv):
    return c.get("/api/t/store-a/conversations/%s" % conv).json()


def test_stop_is_confirmed_once_recorded_and_nothing_follows_until_start(real, admin):
    c = client_for("agent-a@x.com", "pw-agent-a")
    first = say(c, "STOP")
    assert (first["action"], first["reply"]) == ("opted_out", STOP_REPLY)
    assert admin.execute("select tenant_id, contact from opt_outs").fetchall() == [(real.world.ta, "lead@x.com")]
    later = say(c, "are you there?", conv=first["conversation_id"])
    fresh_chat = say(c, "hello again")  # a new chat is still the same person
    assert [(x["action"], x["reply"]) for x in (later, fresh_chat)] == [("suppressed", "")] * 2
    d = thread(c, first["conversation_id"])
    assert d["opted_out"] is True
    assert [(m["sender"], m["body"]) for m in d["messages"]] == [("customer", "STOP"), ("agent", STOP_REPLY), ("customer", "are you there?")]
    assert d["messages"][-1]["meta"]["action"] == "suppressed" and real.model.calls == 0
    back = say(c, "START", conv=first["conversation_id"])
    assert (back["action"], back["reply"]) == ("opted_in", START_REPLY)
    assert admin.execute("select count(*) from opt_outs").fetchone()[0] == 0
    log = client_for("admin-a@x.com", "pw-admin-a").get("/api/t/store-a/audit").json()["items"]
    assert {"chat.opted_out", "chat.suppressed", "chat.opted_in"} <= {e["action"] for e in log}


def test_a_case_with_a_person_still_honours_stop_and_never_gets_the_held_message_after_it(real):
    c = client_for("agent-a@x.com", "pw-agent-a")
    first = say(c, "I will sue you")
    conv = first["conversation_id"]
    assert say(c, "hello??", conv=conv)["action"] == "held"
    assert say(c, "START", conv=conv)["action"] == "held"               # never opted out: still the person's case
    stopped = say(c, "STOP", conv=conv)
    assert (stopped["action"], stopped["reply"]) == ("opted_out", STOP_REPLY)
    after = say(c, "hello?", conv=conv)
    assert (after["action"], after["reply"]) == ("suppressed", "")
    d = thread(c, conv)
    assert d["conversation"]["status"] == "escalated" and d["handoff"]["status"] == "open"


def test_a_person_cannot_send_to_an_opted_out_contact_but_can_close_the_case(real):
    c = client_for("agent-a@x.com", "pw-agent-a")
    conv = say(c, "Stop texting me, my lawyer will write")["conversation_id"]
    d = thread(c, conv)
    assert d["handoff"]["reason"] == "legal" and d["opted_out"] is True
    url = "/api/t/store-a/handoffs/%s/resolve" % d["handoff"]["id"]
    refused = c.post(url, json={"reply": "Sorry about that."})
    assert refused.status_code == 409 and "opted out" in refused.json()["detail"]
    assert c.post(url, json={"reply": "", "note": "called instead"}).status_code == 200
    after = thread(c, conv)
    assert after["conversation"]["status"] == "resolved" and [m["sender"] for m in after["messages"]] == ["customer", "agent"]


def test_a_reply_is_still_required_for_everyone_else(real):
    c = client_for("agent-a@x.com", "pw-agent-a")
    d = thread(c, say(c, "I will sue you")["conversation_id"])
    url = "/api/t/store-a/handoffs/%s/resolve" % d["handoff"]["id"]
    assert c.post(url, json={"reply": "   "}).status_code == 422


def test_a_legal_threat_after_stop_opens_a_case_and_sends_nothing(real):
    c = client_for("agent-a@x.com", "pw-agent-a")
    conv = say(c, "STOP")["conversation_id"]
    r = say(c, "my lawyer will hear of this", conv=conv)
    assert (r["action"], r["reply"]) == ("suppressed", "")
    d = thread(c, conv)
    assert d["handoff"]["reason"] == "legal" and d["conversation"]["status"] == "escalated"


def test_one_stores_stop_is_not_another_stores(real):
    say(client_for("agent-a@x.com", "pw-agent-a"), "STOP")
    b = client_for("agent-b@x.com", "pw-agent-b")
    assert say(b, "what is the return window?", store="store-b")["action"] != "suppressed"
    with db.tx(tenant_id=str(real.world.tb), user_id=str(real.world.agent_b), role="agent") as c:
        assert c.execute("select count(*) as n from opt_outs").fetchone()["n"] == 0
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("insert into opt_outs (tenant_id, contact) values (%s, 'z@x.com')", (real.world.ta,))
    with db.tx() as c:
        assert c.execute("select count(*) as n from opt_outs").fetchone()["n"] == 0


def test_an_admin_switches_a_store_to_the_insurance_rules_and_an_agent_cannot(real):
    agent, adm = client_for("agent-a@x.com", "pw-agent-a"), client_for("admin-a@x.com", "pw-admin-a")
    assert agent.get("/api/t/store-a/chat").json() == {"rules": "shop"}
    assert agent.put("/api/t/store-a/settings/rules", json={"rules": "insurance"}).status_code == 403
    assert adm.put("/api/t/store-a/settings/rules", json={"rules": "casino"}).status_code == 422
    assert adm.put("/api/t/store-a/settings/rules", json={"rules": "insurance"}).status_code == 200
    assert agent.get("/api/t/store-a/chat").json() == {"rules": "insurance"}
    assert agent.get("/api/t/store-a/chat").status_code == 200
    r = say(agent, "Can you guarantee my life insurance gets approved?")
    assert (r["action"], r["escalation_reason"]) == ("escalated", "insurance: approval question") and real.model.calls == 0
    assert "rules.update" in [e["action"] for e in adm.get("/api/t/store-a/audit").json()["items"]]
    assert client_for("agent-b@x.com", "pw-agent-b").get("/api/t/store-b/chat").json() == {"rules": "shop"}


@pytest.mark.parametrize("stored,expected", [("shop", SHOP), ("insurance", INSURANCE)])
def test_the_console_engine_is_built_with_the_stores_rules(monkeypatch, stored, expected):
    monkeypatch.setattr(engine, "decrypt_token", lambda enc: "tok")
    monkeypatch.setattr(engine, "llm_settings_from_env", lambda: {"groq_key": "k"})
    built = engine.build_agent({"shop_domain": "a.myshopify.com", "shopify_token_enc": "x", "policy_md": "## A\nb", "rules": stored})
    assert built._rules is expected
