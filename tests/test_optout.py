"""STOP and START, on the agent and on every front that sends for it. The rule: one plain confirmation, then nothing is sent
to that contact until START. No network, no model where the path must not reach one."""
import json

import pytest
from fastapi.testclient import TestClient

from agent.core import SupportAgent
from agent.discord_handoff import ticket_from_result
from agent.gorgias_lane import draft_note
from agent.optout import START_REPLY, STOP_REPLY, FileOptOuts, MemoryOptOuts, classify
from agent.whatsapp_fake import FakeGraph, notification, sign, text_message
from agent.whatsapp_lane import NON_TEXT_REPLY, WhatsAppDesk, conversation_id
from agent.zendesk import TAG_OPTED_OUT
from serve import create_app, whatsapp_from_env

from conftest import FakeShop, NoLLM, ScriptedLLM, TRIAGE_ORDER, order
from test_zendesk_lane import build, fresh

LEAD = "lead@example.com"


def agent(llm=None, **kw):
    return SupportAgent(llm or NoLLM(), FakeShop(orders={"1019": ("miguel@example.com", order())}), [], **kw)


@pytest.mark.parametrize("message", [
    "STOP", "stop", " Stop. ", "STOP!!!", "Stop, please", "please stop", "stop it", "STOPALL", "stop all", "UNSUBSCRIBE",
    "Cancel", "END", "quit", "revoke", "opt-out", "OPTOUT", "STOP \U0001f64f",
    "Stop texting me", "please stop messaging me about this", "stop contacting this number", "Please stop texting.",
    "can you stop sending me messages", "stop sending me these texts", "unsubscribe me from this", "remove me from your list",
    "take my number off your list", "don't text me again", "Do not message me.", "dont contact me anymore please",
    "I want to unsubscribe", "opt me out", "Don\u2019t text me again",
])
def test_these_opt_a_contact_out(message):
    assert classify(message) == "stop"


@pytest.mark.parametrize("message", [
    "cancel order 1019", "Can I cancel #1019?", "stop the shipment please", "Did the tracking stop updating?",
    "When does the sale end?", "I can't stop laughing", "please don't stop texting me", "never stop messaging me",
    "don't text me the tracking number, email it", "stop sending me the wrong size", "Where is my order?",
    "how do I stop a return", "", "   ", "stop 1019",
])
def test_these_are_ordinary_messages(message):
    assert classify(message) is None


@pytest.mark.parametrize("message", ["START", "start", "Start.", "unstop", "start please"])
def test_start_words(message):
    assert classify(message) == "start"


def test_stop_is_confirmed_once_and_nothing_follows_it_and_no_model_ever_reads_any_of_it():
    a = agent()
    first = a.handle("STOP", LEAD)
    assert (first.action, first.reply, first.intent) == ("opted_out", STOP_REPLY, "opt_out")
    for later in ("STOP", "Where is order 1019?", "hello??", "How much is it?"):
        r = a.handle(later, LEAD)
        assert (r.action, r.reply, r.escalation_reason) == ("suppressed", "", None), later


def test_start_opts_back_in_with_one_line_and_the_agent_answers_again():
    llm = ScriptedLLM(TRIAGE_ORDER, ["Your order #1019 is paid and hasn't shipped yet."])
    a = agent(llm)
    a.handle("STOP", "miguel@example.com")
    back = a.handle("START", "miguel@example.com")
    assert (back.action, back.reply, back.intent) == ("opted_in", START_REPLY, "opt_in") and llm.calls == []
    assert a.handle("Where is order 1019?", "miguel@example.com").action == "replied"


def test_start_from_someone_who_never_opted_out_is_an_ordinary_message():
    triage = dict(TRIAGE_ORDER, intent="other", order_number=None)
    assert agent(ScriptedLLM(triage)).handle("START", LEAD).escalation_reason == "out of scope"


def test_one_contacts_stop_leaves_everyone_else_alone_and_the_email_is_matched_without_case():
    a = agent(ScriptedLLM(TRIAGE_ORDER, ["Your order #1019 is paid and hasn't shipped yet."]))
    a.handle("STOP", "Lead@Example.com", "c1")
    assert a.handle("hello", LEAD, "c2").action == "suppressed"                   # the same person, another chat
    assert a.handle("Where is order 1019?", "miguel@example.com").action == "replied"


def test_without_an_email_the_conversation_is_the_contact():
    a = agent()
    assert a.handle("stop", "", "wa-abc").action == "opted_out"
    assert a.handle("hi", "", "wa-abc").action == "suppressed"


def test_a_stop_with_a_legal_threat_is_confirmed_and_still_reaches_a_person():
    tickets = []
    a = agent(handoff=lambda res, conv, msg: tickets.append(ticket_from_result(res, "T-1")))
    r = a.handle("Stop texting me or my lawyer will hear about it", LEAD)
    assert (r.action, r.reply, r.escalation_reason) == ("escalated", STOP_REPLY, "legal")
    assert a.handle("ok", LEAD).action == "suppressed"
    assert [t["reason"] for t in tickets] == ["legal"]


def test_a_legal_threat_from_an_opted_out_contact_reaches_a_person_and_sends_nothing():
    tickets = []
    a = agent(handoff=lambda res, conv, msg: tickets.append(ticket_from_result(res, "T-2")))
    a.handle("STOP", LEAD)
    r = a.handle("My lawyer will be in touch", LEAD)
    assert (r.action, r.reply, r.escalation_reason) == ("suppressed", "", "legal")
    assert [t["reason"] for t in tickets] == ["legal"]


def test_an_ordinary_message_from_an_opted_out_contact_opens_no_ticket():
    assert ticket_from_result(type("R", (), {"action": "suppressed", "escalation_reason": None})(), "T") is None


class Broken(MemoryOptOuts):
    def __init__(self, read=False, write=False):
        super().__init__()
        self.read, self.write = read, write

    def opted_out(self, contact):
        if self.read:
            raise OSError("disk")
        return super().opted_out(contact)

    def opt_out(self, contact):
        if self.write:
            raise OSError("disk")
        super().opt_out(contact)


def test_a_record_that_cannot_be_read_sends_nothing_and_gets_a_person():
    r = agent(optouts=Broken(read=True)).handle("hello", LEAD)
    assert (r.action, r.reply, r.escalation_reason) == ("suppressed", "", "opt-out record unavailable")


def test_a_stop_that_cannot_be_recorded_is_never_confirmed():
    r = agent(optouts=Broken(write=True)).handle("STOP", LEAD)
    assert (r.action, r.reply, r.escalation_reason) == ("suppressed", "", "opt-out could not be recorded")


def test_a_stop_with_no_contact_to_record_is_never_confirmed():
    r = agent().handle("STOP", "", None)
    assert (r.action, r.reply) == ("suppressed", "")


def test_the_file_record_survives_a_restart_and_holds_no_address(tmp_path):
    path = tmp_path / "logs" / "opt_outs.jsonl"
    agent(optouts=FileOptOuts(path)).handle("STOP", LEAD)
    assert agent(optouts=FileOptOuts(path)).handle("hi", LEAD).action == "suppressed"
    assert "lead@example.com" not in path.read_text(encoding="utf-8")
    agent(optouts=FileOptOuts(path)).handle("START", LEAD)
    assert not FileOptOuts(path).opted_out(LEAD)                                    # the last line wins


def test_a_half_written_line_does_not_lose_the_lines_around_it(tmp_path):
    path = tmp_path / "opt_outs.jsonl"
    record = FileOptOuts(path)
    record.opt_out("a@example.com")
    with path.open("a", encoding="utf-8") as f:
        f.write('{"contact": "ab\n[1]\n')
    record.opt_out("b@example.com")
    assert record.opted_out("a@example.com") and record.opted_out("b@example.com")


# ---- the fronts -------------------------------------------------------------------------------------------------------------

def test_support_over_http_answers_stop_once_then_returns_an_empty_reply():
    c = TestClient(create_app(lambda: agent()))
    body = {"message": "STOP", "email": LEAD}
    assert c.post("/support", json=body).json()["reply"] == STOP_REPLY
    again = c.post("/support", json=dict(body, message="hello")).json()
    assert (again["action"], again["reply"]) == ("suppressed", "")


def desk_with(record, a):
    graph = FakeGraph()
    d = WhatsAppDesk(app_secret="s", verify_token="v", phone_number_id="PN1", access_token="t", http=graph,
                     responder=lambda text, cid: a.handle(text, "", cid), muted=record.opted_out)
    return d, graph


def post(d, *messages):
    raw = notification(*messages)
    return d.receive(sign(raw, "s"), raw)


def test_whatsapp_sends_the_confirmation_and_then_not_one_more_message_of_any_kind():
    record = MemoryOptOuts()
    d, graph = desk_with(record, agent(optouts=record))
    post(d, text_message("w1", "639170000001", "STOP"))
    post(d, text_message("w2", "639170000001", "where is my order"))
    post(d, {"from": "639170000001", "id": "w3", "type": "image"})
    assert [body["text"]["body"] for _, _, body in graph.calls] == [STOP_REPLY]
    post(d, {"from": "639170000002", "id": "w4", "type": "image"})                  # someone else still gets the nudge
    assert graph.calls[-1][2]["text"]["body"] == NON_TEXT_REPLY


def test_the_server_gives_the_whatsapp_lane_the_record():
    record = MemoryOptOuts()
    env = {n: "x" for n in ("WHATSAPP_APP_SECRET", "WHATSAPP_VERIFY_TOKEN", "WHATSAPP_PHONE_NUMBER_ID", "WHATSAPP_ACCESS_TOKEN")}
    d = whatsapp_from_env(env, lambda: agent(optouts=record), optouts=record)
    record.opt_out(conversation_id("639170000001"))
    assert d._muted(conversation_id("639170000001")) and not d._muted(conversation_id("639170000002"))


def test_a_record_the_lane_cannot_read_silences_the_non_text_nudge():
    d, graph = desk_with(Broken(read=True), agent())
    post(d, {"from": "639170000001", "id": "w1", "type": "image"})
    assert graph.calls == []


def test_zendesk_posts_only_a_private_note_for_an_opted_out_contact():
    lane, fake, _, _ = build(NoLLM(), mode="auto")
    fresh(fake, "501", "STOP")
    assert lane.handle_ticket("501").status == "drafted"                            # the confirmation waits for a person
    fresh(fake, "502", "Where is order 1019?")
    r = lane.handle_ticket("502")
    assert r.status == "suppressed" and TAG_OPTED_OUT in fake.tickets["502"]["tags"]
    assert "opted out" in fake.comments["502"][-1]["body"] and fake.comments["502"][-1]["public"] is False
    assert not any(c["public"] for c in fake.comments["502"][1:]) and fake.comments["502"][0]["public"]


def test_a_gorgias_draft_tells_the_person_to_send_nothing():
    a = agent()
    a.handle("STOP", LEAD)
    note = draft_note({"id": 7}, a.handle("hello", LEAD))
    assert "Send nothing" in note and "holding reply" not in note


def test_the_widget_answers_stop_once_and_then_with_nothing():
    from test_chat_api import A, KEY_A, Rig
    t = Rig()
    first = t.say("STOP").json()
    assert first["reply"] == STOP_REPLY and first["action"] == "opted_out"
    again = t.say("are you there?", token=first["conversation_id"]).json()
    assert (again["reply"], again["action"]) == ("", "suppressed")
