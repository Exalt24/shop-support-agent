"""The Zendesk lane against the in-process FAKE (agent/zendesk_fake.py). No network, no token, no account. Each rule is one the saved
vendor pages state or one the lane itself promises, and each has a mutant in mutation_check.py."""
import base64
import hashlib
import hmac
import json
import random
from datetime import datetime, timezone

import pytest

from agent.core import SupportAgent, TRIAGE_SYSTEM
from agent.zendesk import (MAX_RETRY_WAIT, MAX_SIGNATURE_AGE, BudgetExceeded, LaneConfig, MeteredLLM, SpendLedger, ZendeskClient,
                           ZendeskLane, answered_tag, auth_header, sign, signature_ok)
from agent.zendesk_fake import AGENT_ID, CUSTOMER_ID, FakeZendesk, rate_limited

from conftest import FakeShop, NoLLM, ScriptedLLM, TRIAGE_ORDER, order

GOOD = "Your order #1019 is paid and hasn't shipped yet. It was placed 2026-09-20 for 250.0 USD."
SECRET = "whsec-test"
NOW = datetime(2026, 12, 5, 10, 0, 0, tzinfo=timezone.utc).timestamp()
TS = "2026-12-05T10:00:00Z"


class AlwaysLLM:
    """Triage JSON for the triage prompt, the grounded answer otherwise, forever. Counts calls."""

    def __init__(self, triage=TRIAGE_ORDER):
        self.triage, self.calls = triage, 0

    def complete(self, system, user, *, max_tokens=1800):
        self.calls += 1
        return json.dumps(self.triage) if system == TRIAGE_SYSTEM else GOOD


def shop():
    return FakeShop(orders={"1019": ("jane@example.com", order())})


def build(llm=None, *, mode="draft", cap=1.0, fake=None, token="tok", max_attempts=4):
    fake = fake or FakeZendesk(token)
    sleeps: list[float] = []
    ledger = SpendLedger(cap_usd=cap, clock=lambda: NOW)
    metered = MeteredLLM(llm or AlwaysLLM(), ledger)
    agent = SupportAgent(metered, shop(), [])
    client = ZendeskClient("shop", token, http=fake, sleep=sleeps.append, max_attempts=max_attempts)
    lane = ZendeskLane(agent, client, SECRET, ledger, LaneConfig(mode=mode), clock=lambda: NOW)
    return lane, fake, ledger, sleeps


def delivery(ticket_id="501", *, secret=SECRET, ts=TS, n=0):
    """A signed webhook delivery. `n` makes a different delivery of the same event, as a retry from Zendesk is."""
    raw = json.dumps({"ticket_id": ticket_id, "n": n}).encode()
    return raw, {"X-Zendesk-Webhook-Signature": sign(secret, ts, raw), "X-Zendesk-Webhook-Signature-Timestamp": ts}


def fresh(fake, tid="501", text="Where is order 1019?"):
    fake.add_ticket(tid, text)
    return tid


# ---- authentication on the wire ------------------------------------------------------------------------------------------

def test_an_oauth_token_is_a_bearer_header_and_an_api_token_is_basic_with_email_slash_token():
    assert auth_header("abc") == "Bearer abc"
    assert auth_header("abc", "a@b.com") == "Basic " + base64.b64encode(b"a@b.com/token:abc").decode()


def test_the_client_authenticates_with_the_token_it_was_given_and_a_wrong_one_is_refused_once():
    lane, fake, _, _ = build(token="right")
    lane2 = build(token="right", fake=fake)[0]
    fresh(fake)
    bad = ZendeskLane(lane._agent, ZendeskClient("shop", "wrong", http=fake, sleep=lambda s: None), SECRET, SpendLedger(1.0), clock=lambda: NOW)
    r = bad.handle_ticket("501")
    assert r.status == "refused" and "http_401" in r.detail
    assert sum(1 for m, u, _ in fake.calls if m == "GET" and u.endswith("/tickets/501")) == 1     # a 401 is not retried
    assert lane2.handle_ticket("501").status == "drafted"


# ---- the webhook signature ------------------------------------------------------------------------------------------------

def test_the_signature_is_base64_hmac_sha256_of_the_timestamp_then_the_body():
    body = b'{"ticket_id": "7"}'
    want = base64.b64encode(hmac.new(b"s3", b"2026-12-05T10:00:00Z" + body, hashlib.sha256).digest()).decode()
    assert sign("s3", "2026-12-05T10:00:00Z", body) == want


def test_a_genuine_delivery_passes_and_each_way_of_changing_it_fails():
    raw, h = delivery()
    assert signature_ok(SECRET, raw, h, NOW)
    assert not signature_ok(SECRET, raw + b" ", h, NOW)                                   # body changed
    assert not signature_ok("other", raw, h, NOW)                                         # another secret
    assert not signature_ok(SECRET, raw, {**h, "X-Zendesk-Webhook-Signature-Timestamp": "2026-12-05T10:00:01Z"}, NOW)
    assert not signature_ok(SECRET, raw, {"X-Zendesk-Webhook-Signature": h["X-Zendesk-Webhook-Signature"]}, NOW)
    assert not signature_ok(SECRET, raw, {}, NOW) and not signature_ok("", raw, h, NOW)


def test_header_names_are_matched_without_regard_to_case():
    raw, h = delivery()
    assert signature_ok(SECRET, raw, {k.lower(): v for k, v in h.items()}, NOW)


def test_an_old_or_future_or_unreadable_timestamp_is_refused():
    raw, h = delivery()
    assert signature_ok(SECRET, raw, h, NOW + MAX_SIGNATURE_AGE)
    assert not signature_ok(SECRET, raw, h, NOW + MAX_SIGNATURE_AGE + 1)
    assert not signature_ok(SECRET, raw, h, NOW - MAX_SIGNATURE_AGE - 1)
    raw2, h2 = delivery(ts="not a time")
    assert not signature_ok(SECRET, raw2, h2, NOW)


def test_a_forged_delivery_reads_nothing_and_writes_nothing():
    lane, fake, _, _ = build()
    fresh(fake)
    raw, h = delivery(secret="forged")
    assert lane.handle_webhook(raw, h).status == "bad_signature" and fake.calls == []


# ---- what the lane posts ---------------------------------------------------------------------------------------------------

def test_in_draft_mode_the_answer_is_a_private_note_with_the_marker_tags_and_a_safe_update():
    lane, fake, _, _ = build(mode="draft")
    fresh(fake)
    stamp = fake.tickets["501"]["updated_at"]
    cid = fake.comments["501"][-1]["id"]
    res = lane.handle_webhook(*delivery())
    assert res.status == "drafted"
    assert fake.notes("501", public=True) == [] and len(fake.notes("501", public=False)) == 1
    assert GOOD in fake.notes("501", public=False)[0]
    assert set(fake.tags("501")) == {answered_tag(cid), "ai_draft"}
    (_, _, put), = [c for c in fake.calls if c[0] == "PUT"]
    t = put["ticket"]
    assert t["safe_update"] is True and t["updated_stamp"] == stamp and t["comment"]["public"] is False


def test_in_auto_mode_an_allowed_intent_is_a_public_reply_without_a_draft_tag():
    lane, fake, _, _ = build(mode="auto")
    fresh(fake)
    res = lane.handle_webhook(*delivery())
    assert res.status == "replied" and fake.notes("501", public=True) == [GOOD]
    assert "ai_draft" not in fake.tags("501")


def test_in_auto_mode_an_intent_outside_the_allowed_list_stays_a_draft():
    lane, fake, _, _ = build(AlwaysLLM(dict(TRIAGE_ORDER, intent="return_request")), mode="auto")
    fresh(fake)
    res = lane.handle_webhook(*delivery())
    assert res.status == "drafted" and fake.notes("501", public=True) == []


def test_a_legal_threat_goes_to_a_person_before_the_model_and_is_never_a_public_reply():
    lane, fake, _, _ = build(NoLLM(), mode="auto")
    fresh(fake, text="I will sue you if my order is not here")
    res = lane.handle_webhook(*delivery())
    assert res.status == "escalated" and fake.notes("501", public=True) == []
    assert "ai_needs_human" in fake.tags("501") and "escalated" in fake.notes("501", public=False)[0]


def test_the_comment_visibility_is_always_sent_because_it_persists_from_the_first_comment():
    lane, fake, _, _ = build(mode="auto")
    fresh(fake)
    lane.handle_webhook(*delivery())
    (_, _, put), = [c for c in fake.calls if c[0] == "PUT"]
    assert isinstance(put["ticket"]["comment"]["public"], bool)


# ---- one answer per customer comment ------------------------------------------------------------------------------------------

def test_the_same_delivery_twice_does_nothing_the_second_time():
    lane, fake, _, _ = build()
    fresh(fake)
    d = delivery()
    assert lane.handle_webhook(*d).status == "drafted"
    calls = len(fake.calls)
    assert lane.handle_webhook(*d).status == "duplicate" and len(fake.calls) == calls


def test_a_new_delivery_for_a_comment_already_answered_writes_nothing():
    lane, fake, _, _ = build()
    fresh(fake)
    lane.handle_webhook(*delivery())
    again = lane.handle_webhook(*delivery(n=1))
    assert again.status == "skipped" and fake.writes() == 1


def test_a_tagged_customer_comment_is_not_answered_even_when_our_note_is_gone():
    """A person deletes the lane's note: the customer's comment is last again, and only its tag says it was answered."""
    lane, fake, _, _ = build()
    fresh(fake)
    lane.handle_webhook(*delivery())
    fake.comments["501"] = fake.comments["501"][:1]                      # the note is removed, the tag stays
    assert any(t.startswith("ai_c") for t in fake.tags("501"))
    writes = fake.writes()
    assert lane.handle_webhook(*delivery(n=4)).status == "skipped" and fake.writes() == writes


def test_a_second_process_with_no_memory_still_does_not_answer_twice():
    lane, fake, _, _ = build()
    fresh(fake)
    lane.handle_webhook(*delivery())
    other = build(fake=fake)[0]
    assert other.handle_webhook(*delivery(n=2)).status == "skipped" and fake.writes() == 1


def test_a_customer_follow_up_is_a_new_comment_and_gets_its_own_answer():
    lane, fake, _, _ = build()
    fresh(fake)
    lane.handle_webhook(*delivery())
    fake.add_comment("501", "And can I change the address?", author_id=CUSTOMER_ID)
    assert lane.handle_webhook(*delivery(n=3)).status == "drafted" and fake.writes() == 2
    assert len([t for t in fake.tags("501") if t.startswith("ai_c")]) == 2


def test_the_lanes_own_comment_never_triggers_another_answer():
    lane, fake, _, _ = build()
    fresh(fake)
    lane.handle_ticket("501")
    assert fake.comments["501"][-1]["author_id"] == AGENT_ID
    assert lane.handle_ticket("501").status == "skipped" and fake.writes() == 1


def test_an_internal_note_or_an_agents_reply_as_the_last_comment_is_not_answered():
    lane, fake, _, _ = build()
    fresh(fake)
    fake.add_comment("501", "customer private aside", author_id=CUSTOMER_ID, public=False)
    assert lane.handle_ticket("501").status == "skipped"
    fake.add_comment("501", "A person replied.", author_id=999, public=True)
    assert lane.handle_ticket("501").status == "skipped" and fake.writes() == 0


def test_a_solved_ticket_is_left_alone():
    lane, fake, _, _ = build()
    fake.add_ticket("9", "thanks, all fixed", status="solved")
    assert lane.handle_ticket("9").status == "skipped" and fake.writes() == 0


def test_a_ticket_with_no_requester_email_is_refused_not_guessed():
    lane, fake, _, _ = build()
    fresh(fake)
    fake.tickets["501"]["email"] = None
    res = lane.handle_ticket("501")
    assert res.status == "refused" and fake.writes() == 0


# ---- the customer's thread is read in full ------------------------------------------------------------------------------------

def test_every_page_of_comments_is_read_so_the_latest_one_is_the_one_answered():
    lane, fake, _, _ = build()
    fresh(fake)
    for i in range(129):
        fake.add_comment("501", f"agent chatter {i}", author_id=AGENT_ID, public=False)
    fake.add_comment("501", "Where is order 1019 now?", author_id=CUSTOMER_ID)
    res = lane.handle_ticket("501")
    gets = [u for m, u, _ in fake.calls if m == "GET" and u.endswith("/comments")]
    assert res.status == "drafted" and len(gets) == 2 and answered_tag(fake.comments["501"][-2]["id"]) in fake.tags("501")


# ---- rate limits and faults ----------------------------------------------------------------------------------------------------

def test_a_429_waits_the_retry_after_header_then_succeeds():
    lane, fake, _, sleeps = build()
    fresh(fake)
    fake.script(*rate_limited(7))
    assert lane.handle_ticket("501").status == "drafted" and sleeps[0] == 7.0


def test_a_huge_retry_after_is_capped():
    lane, fake, _, sleeps = build()
    fresh(fake)
    fake.script(*rate_limited(100000))
    lane.handle_ticket("501")
    assert sleeps[0] == MAX_RETRY_WAIT


def test_a_503_is_retried_and_a_dropped_connection_is_retried():
    lane, fake, _, _ = build()
    fresh(fake)
    fake.script(503)
    fake.drop()
    assert lane.handle_ticket("501").status == "drafted" and fake.writes() == 1


def test_a_server_that_keeps_failing_ends_as_refused_not_a_hang():
    lane, fake, _, sleeps = build(max_attempts=3)
    fresh(fake)
    for _ in range(9):
        fake.script(503)
    res = lane.handle_ticket("501")
    assert res.status == "refused" and fake.writes() == 0 and len(sleeps) == 2


def test_a_lost_answer_to_the_update_does_not_post_a_second_note():
    lane, fake, _, _ = build()
    fresh(fake)
    fake.lose_response()
    res = lane.handle_ticket("501")
    assert res.status == "duplicate" and len(fake.notes("501", public=False)) == 1 and fake.writes() == 1


def test_a_422_is_not_retried():
    lane, fake, _, _ = build()
    fresh(fake)
    fake.script(422, {"error": "UnprocessableEntity"})                 # the GET answers 422: no retry
    res = lane.handle_ticket("501")
    assert res.status == "refused" and len(fake.calls) == 1


# ---- safe_update ---------------------------------------------------------------------------------------------------------------

def test_when_the_customer_writes_during_the_turn_the_conflict_is_answered_with_a_fresh_read_and_the_new_comment_is_answered():
    lane, fake, _, _ = build()
    fresh(fake)
    fake.customer_writes("501", "Actually, what about order 1019's tracking?")
    res = lane.handle_ticket("501")
    assert res.status == "drafted" and fake.writes() == 2                       # the first update was refused (409), the second landed
    assert fake.comments["501"][-2]["body"].startswith("Actually")
    assert fake.tags("501")[0] == answered_tag(fake.comments["501"][-2]["id"])


def test_a_ticket_that_keeps_changing_is_refused_after_the_retries():
    lane, fake, _, _ = build()
    fresh(fake)
    for i in range(5):
        fake.customer_writes("501", f"more {i}")
    res = lane.handle_ticket("501")
    assert res.status == "refused" and fake.notes("501", public=False) == []


# ---- the daily spend cap ------------------------------------------------------------------------------------------------------

def test_cost_is_tokens_as_characters_over_four_rounded_up_priced_per_million():
    s = SpendLedger(cap_usd=1.0, usd_in=2.0, usd_out=10.0)
    assert s.cost(5, 5) == 2 * 2.0 / 1e6 + 2 * 10.0 / 1e6


def test_a_call_that_would_pass_the_cap_is_never_made():
    ledger = SpendLedger(cap_usd=0.0000001, clock=lambda: NOW)
    inner = AlwaysLLM()
    with pytest.raises(BudgetExceeded):
        MeteredLLM(inner, ledger).complete("system", "user", max_tokens=1800)
    assert inner.calls == 0 and ledger.refusals == 1


def test_spend_adds_up_across_calls_and_stops_the_model_when_the_cap_is_reached():
    lane, fake, ledger, _ = build(cap=0.0)
    fresh(fake)
    res = lane.handle_ticket("501")
    assert res.status == "paused" and "ai_budget_paused" in fake.tags("501") and fake.notes("501", public=True) == []


def test_the_cap_binds_mid_day_after_real_spend():
    lane, fake, ledger, _ = build(cap=0.01)
    ledger.add(0.01)                                                   # the day's allowance is spent
    fresh(fake)
    assert lane.handle_ticket("501").status == "paused"
    ledger.clock = lambda: NOW + 86400                                 # the next UTC day starts empty
    fake.add_comment("501", "Any news on order 1019?", author_id=CUSTOMER_ID)
    assert lane.handle_ticket("501").status == "drafted"


def test_a_turn_the_floor_escalates_is_an_escalation_even_on_a_paused_day():
    lane, fake, _, _ = build(NoLLM(), cap=0.0, mode="auto")
    fresh(fake, text="my lawyer will call you")
    assert lane.handle_ticket("501").status == "escalated"


def test_a_model_outage_is_an_escalation_not_a_budget_pause():
    class Down:
        def complete(self, system, user, *, max_tokens=1800):
            from agent.llm import LLMError
            raise LLMError("down")
    lane, fake, _, _ = build(Down())
    fresh(fake)
    assert lane.handle_ticket("501").status == "escalated" and "ai_budget_paused" not in fake.tags("501")


def test_real_spend_is_recorded_for_each_model_call_of_a_turn():
    lane, fake, ledger, _ = build()
    fresh(fake)
    lane.handle_ticket("501")
    assert ledger.spent() > 0


# ---- what is kept out ----------------------------------------------------------------------------------------------------------

def test_the_audit_record_holds_no_customer_words_no_email_and_no_token():
    class Sink:
        def __init__(self):
            self.rows = []

        def write(self, record):
            self.rows.append(record)
    lane, fake, ledger, _ = build()
    lane._audit = sink = Sink()
    fresh(fake, text="Where is order 1019? My phone is 0917 123 4567")
    lane.handle_ticket("501")
    blob = json.dumps(sink.rows)
    assert sink.rows and "0917" not in blob and "jane@example.com" not in blob and "tok" not in blob.replace("ticket", "")


# ---- seeded random worlds ------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("seed", range(120))
def test_random_worlds_keep_the_rules(seed):
    rnd = random.Random(seed)
    mode = rnd.choice(["draft", "auto"])
    lane, fake, ledger, sleeps = build(mode=mode, cap=rnd.choice([1.0, 0.002, 0.0]), max_attempts=4)
    ids = [str(600 + i) for i in range(rnd.randint(1, 3))]
    for tid in ids:
        fake.add_ticket(tid, rnd.choice(["Where is order 1019?", "I will sue", "order 1019 tracking?"]),
                        status=rnd.choice(["open"] * 4 + ["solved"]))
    for _ in range(rnd.randint(4, 14)):
        tid = rnd.choice(ids)
        roll = rnd.random()
        if roll < 0.25:
            fake.add_comment(tid, rnd.choice(["still waiting", "hello?"]), author_id=CUSTOMER_ID, public=rnd.random() < 0.9)
        elif roll < 0.35:
            fake.add_comment(tid, "a person replied", author_id=999)
        elif roll < 0.5:
            fake.script(*rnd.choice([rate_limited(2), (503, None, {}), (503, None, {})]))
        elif roll < 0.6:
            fake.drop()
        elif roll < 0.7:
            fake.lose_response()
        elif roll < 0.8:
            fake.customer_writes(tid, "extra question")
        lane.handle_ticket(tid)
        if rnd.random() < 0.3:
            lane.handle_ticket(tid)                                    # a duplicate delivery
    for tid in ids:
        agent_comments = [c for c in fake.comments[tid] if c["author_id"] == AGENT_ID]
        marks = [t for t in fake.tags(tid) if t.startswith("ai_c")]
        assert len(agent_comments) <= len(marks) + 0 and len(set(marks)) == len(marks)   # no comment answered twice
        assert len(agent_comments) == len(marks)                                          # every landed note carries its marker
        if mode == "draft":
            assert not any(c["public"] for c in agent_comments)
        if fake.tickets[tid]["status"] == "solved":
            assert agent_comments == []
    assert ledger.spent() <= ledger.cap_usd + 1e-9
