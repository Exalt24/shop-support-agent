"""The Gorgias lane: which tickets get a draft note, once per customer message, and never anything the customer sees."""
import random

import pytest

from agent import gorgias_lane as lane
from agent.core import Result
from agent.gorgias import GorgiasError


class Helpdesk:
    """Tickets as the API shows them. A note can fail before it lands, or land and lose its answer."""

    def __init__(self, tickets, fault=lambda: None):
        self.store = {t["id"]: t for t in tickets}
        self.fault, self.next_id, self.notes = fault, 1000, []

    def tickets(self, limit=30):
        yield from [{k: v for k, v in t.items() if k != "messages"} for t in self.store.values()]

    def ticket(self, ticket_id):
        if self.fault() == "read":
            raise GorgiasError("read failed")
        t = self.store[ticket_id]
        return {**t, "messages": list(t["messages"])}

    def note(self, ticket_id, text, *, author_email):
        fault = self.fault()
        if fault == "write":
            raise GorgiasError("refused")
        self.next_id += 1
        self.store[ticket_id]["messages"].append(message(self.next_id, text, from_agent=True, public=False, channel="internal-note"))
        self.notes.append((ticket_id, text))
        if fault == "lost":
            raise GorgiasError("no answer from Gorgias")


def message(mid, text, *, from_agent=False, public=True, channel="email", email="kim@example.com"):
    return {"id": mid, "body_text": text, "from_agent": from_agent, "public": public, "channel": channel,
            "sender": {"email": email}, "created_datetime": "2026-12-30T00:00:%09d" % mid}


def ticket(tid, messages, status="open", spam=False):
    return {"id": tid, "status": status, "spam": spam, "messages": messages, "customer": {"email": "kim@example.com"}}


class Agent:
    def __init__(self, action="replied"):
        self.action, self.seen = action, []

    def handle(self, text, email, conversation_id):
        self.seen.append((text, email, conversation_id))
        return Result(action=self.action, reply="Here is the answer.", escalation_reason="legal threat" if self.action == "escalated" else None)


def quiet(_):
    pass


def test_a_waiting_ticket_gets_one_note_and_a_second_run_writes_nothing():
    desk, agent = Helpdesk([ticket(1, [message(1, "where is order #1001?")])]), Agent()
    assert lane.run(desk, agent, "a@example.com", out=quiet) == {"open": 1, "drafted": 1, "failed": 0}
    assert lane.run(desk, agent, "a@example.com", out=quiet)["drafted"] == 0
    assert desk.notes == [(1, "Draft from the support agent for message 1\nHere is the answer.")]
    assert agent.seen == [("where is order #1001?", "kim@example.com", "gorgias-1")]


def test_an_answered_closed_or_spam_ticket_is_left_alone_and_a_new_message_is_drafted_again():
    desk = Helpdesk([ticket(1, [message(1, "q"), message(2, "a", from_agent=True)]), ticket(2, [message(3, "q")], status="closed"),
                     ticket(3, [message(4, "q")], spam=True)])
    assert lane.run(desk, Agent(), "a@example.com", out=quiet)["drafted"] == 0
    desk.store[1]["messages"].append(message(5, "and my refund?"))
    assert lane.run(desk, Agent(), "a@example.com", out=quiet)["drafted"] == 1


def test_an_escalation_says_so_in_the_note_and_a_dry_run_writes_nothing():
    desk, lines = Helpdesk([ticket(1, [message(1, "I will sue")])]), []
    assert lane.run(desk, Agent("escalated"), "a@example.com", dry_run=True, out=lines.append)["drafted"] == 1
    assert desk.notes == [] and "Needs a person: legal threat" in lines[0]


def test_the_command_names_what_is_missing(capsys):
    assert lane.main([], {"GORGIAS_DOMAIN": "x"}) == 2
    assert "GORGIAS_EMAIL, GORGIAS_API_KEY" in capsys.readouterr().err


@pytest.mark.parametrize("seed", range(120))
def test_no_message_is_drafted_twice_and_every_waiting_one_is_drafted_once_faults_stop(seed):
    rng = random.Random(seed)
    ids = iter(range(1, 500))
    desk = Helpdesk([ticket(n, [message(next(ids), "q")], status=rng.choice(["open", "open", "closed"])) for n in range(1, 6)])
    faults = {"on": True}
    desk.fault = lambda: rng.choice([None, None, "read", "write", "lost"]) if faults["on"] else None
    for _ in range(12):
        lane.run(desk, Agent(rng.choice(["replied", "escalated"])), "a@example.com", out=quiet)
        t = desk.store[rng.randint(1, 5)]
        move = rng.random()
        if move < 0.3:
            t["messages"].append(message(next(ids), "again"))
        elif move < 0.45:
            t["messages"].append(message(next(ids), "staff answer", from_agent=True))
        elif move < 0.55:
            t["status"] = "open" if t["status"] == "closed" else "closed"
    faults["on"] = False
    lane.run(desk, Agent(), "a@example.com", out=quiet)
    drafted = [text.split("\n")[0] for _, text in desk.notes]
    assert len(drafted) == len(set(drafted))
    for t in desk.store.values():
        if t["status"] == "open":
            assert lane.waiting_message(t) is None
