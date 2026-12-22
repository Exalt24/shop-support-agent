"""The Gorgias client against a stand-in that follows the public API pages: Basic auth, cursor paging, 429 with Retry-After, messages."""
import base64
import random

import pytest

from agent.gorgias import GorgiasClient, GorgiasError
from agent.zoho_crm import TransportError


class Reply:
    def __init__(self, status, payload=None, headers=None):
        self.status_code, self._payload, self.headers, self.text = status, payload, headers or {}, ""

    def json(self):
        return self._payload


class StandIn:
    def __init__(self, tickets=0, faults=()):
        self.tickets = [{"id": i} for i in range(1, tickets + 1)]
        self.messages, self.faults, self.calls = [], list(faults), []
        self.auth = "Basic " + base64.b64encode(b"a@shop.test:key").decode()

    def request(self, method, url, *, headers, params=None, body=None):
        self.calls.append((method, url, params))
        if headers.get("Authorization") != self.auth:
            return Reply(401)
        if self.faults:
            fault = self.faults.pop(0)
            if isinstance(fault, Exception):
                raise fault
            return fault
        if method == "GET" and url == "https://shop.gorgias.com/api/tickets":
            start, size = int(params.get("cursor") or 0), int(params["limit"])
            more = str(start + size) if start + size < len(self.tickets) else None
            return Reply(200, {"data": self.tickets[start:start + size], "meta": {"next_cursor": more}})
        if method == "POST" and url == "https://shop.gorgias.com/api/tickets/7/messages":
            self.messages.append(body)
            return Reply(201, dict(body, id=len(self.messages)))
        return Reply(404)


def client(stand_in, key="key", waits=None):
    return GorgiasClient("shop", "a@shop.test", key, transport=stand_in, sleep=(waits.append if waits is not None else lambda s: None))


@pytest.mark.parametrize("count", [0, 1, 2, 3, 4, 7])
def test_every_ticket_is_read_once_across_pages(count):
    assert [t["id"] for t in client(StandIn(count)).tickets(limit=3)] == list(range(1, count + 1))


def test_a_repeated_cursor_stops_the_read():
    page = Reply(200, {"data": [], "meta": {"next_cursor": "x"}})
    with pytest.raises(GorgiasError):
        list(client(StandIn(faults=[page, page, page])).tickets())


def test_a_bad_key_is_reported_with_its_status():
    with pytest.raises(GorgiasError) as e:
        list(client(StandIn(1), key="wrong").tickets())
    assert e.value.status == 401


def test_a_rate_limit_waits_the_time_the_server_names():
    waits = []
    stand_in = StandIn(1, faults=[Reply(429, headers={"Retry-After": "5"})])
    assert len(list(client(stand_in, waits=waits).tickets())) == 1
    assert waits == [5.0]


def test_a_note_is_private_and_a_reply_goes_to_the_customer():
    stand_in = StandIn()
    client(stand_in).note(7, "draft answer", author_email="a@shop.test")
    client(stand_in).reply(7, "your order shipped", from_email="a@shop.test", to_email="c@mail.test")
    note, reply = stand_in.messages
    assert (note["channel"], note["public"], note["from_agent"], note["via"]) == ("internal-note", False, True, "api")
    assert "receiver" not in note and "sent_datetime" not in note
    assert (reply["channel"], reply["public"]) == ("email", True)
    assert reply["source"]["to"] == [{"address": "c@mail.test"}]


@pytest.mark.parametrize("fault", [Reply(500), TransportError("ReadTimeout")])
def test_a_failed_write_is_never_sent_twice(fault):
    stand_in = StandIn(faults=[fault])
    with pytest.raises(GorgiasError):
        client(stand_in).reply(7, "hello", from_email="a@shop.test", to_email="c@mail.test")
    assert len(stand_in.calls) == 1


def test_a_rate_limited_write_is_sent_again():
    stand_in = StandIn(faults=[Reply(429, headers={"Retry-After": "1"})])
    client(stand_in).note(7, "x", author_email="a@shop.test")
    assert len(stand_in.messages) == 1 and len(stand_in.calls) == 2


@pytest.mark.parametrize("fault", [Reply(503), TransportError("ConnectError")])
def test_a_read_is_tried_again_after_a_server_fault(fault):
    assert len(list(client(StandIn(2, faults=[fault])).tickets())) == 2


def test_an_empty_message_and_a_bad_domain_are_refused():
    with pytest.raises(ValueError):
        client(StandIn()).note(7, "  ", author_email="a@shop.test")
    with pytest.raises(ValueError):
        GorgiasClient("evil.example/x", "a@shop.test", "key")


class Flaky(StandIn):
    """A server that can fail before or after it has stored a message, with rate limits and dropped connections mixed in."""

    def __init__(self, rng, tickets):
        super().__init__(tickets)
        self.rng = rng

    def request(self, method, url, **kwargs):
        kind = self.rng.choice(["ok", "ok", "ok", "429", "503", "drop", "stored-then-drop"])
        if kind == "429":
            return Reply(429, headers={"Retry-After": str(self.rng.randint(0, 3))})
        if kind == "503":
            return Reply(503)
        if kind == "drop":
            raise TransportError("ReadTimeout")
        answer = super().request(method, url, **kwargs)
        if kind == "stored-then-drop":
            raise TransportError("ReadTimeout")
        return answer


@pytest.mark.parametrize("seed", range(150))
def test_random_faults_never_lose_or_repeat_anything(seed):
    rng = random.Random(seed)
    server = Flaky(rng, rng.randint(0, 12))
    api = client(server)
    try:
        read = [t["id"] for t in api.tickets(limit=rng.randint(1, 5))]
    except GorgiasError:
        pass
    else:
        assert read == [t["id"] for t in server.tickets]
    for n in range(6):
        before = len(server.messages)
        try:
            api.note(7, f"m{n}", author_email="a@shop.test")
        except GorgiasError:
            assert len(server.messages) - before <= 1
        else:
            assert len(server.messages) - before == 1
    bodies = [m["body_text"] for m in server.messages]
    assert len(bodies) == len(set(bodies))
