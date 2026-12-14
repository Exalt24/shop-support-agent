"""The five questions and the freshness line, on stored messages. Every answer must carry freshness, and every cited message its sender and time."""
import pytest

from wb_helpers import APPROVED, DESIGN, FAMILY, LUIS, MAYA, NINA, OPS, OWNER, FakeClock, epoch, group_message, rows, status_event
from wabrain.brain import Brain, render
from wabrain.ingest import Ingest

NOW = epoch(2026, 12, 14, 10, 0)           # 18:00 in Manila on Monday 2026-12-14
NAMES = {MAYA: "Maya Santos", LUIS: "Luis Reyes", NINA: "Nina Cruz"}


class Seed:
    def __init__(self, env, status="WORKING"):
        self.env = env
        self.ing = Ingest(env.admin_dsn, APPROVED, schema=env.schema, clock=lambda: float(NOW))
        self.ing.sync_approved()
        self.n = 0
        if status:
            self.ing.handle_event(status_event(status, NOW - 3600))
        self.brain = Brain(env.settings(approved=APPROVED), clock=FakeClock(float(NOW)))

    def say(self, chat, who, body, ts, **kw):
        self.n += 1
        if who == OWNER:
            ev = group_message(chat, OWNER, "Owner", body, ts, "S%d" % self.n, from_me=True)
        else:
            ev = group_message(chat, who, NAMES[who], body, ts, "S%d" % self.n)
        assert self.ing.handle_event(ev)["result"] == "stored"
        return ev["payload"]["id"]


@pytest.fixture
def seed(env):
    s = Seed(env)
    yield s
    s.ing.close()


def every_cited_message(result):
    out = []
    for key in ("messages", "hits"):
        out += result.get(key, [])
    for p in result.get("people", []):
        out += p["messages"]
    out += [t["message"] for t in result.get("tasks", [])]
    out += [i["message"] for i in result.get("items", [])]
    return out


def check_contract(result):
    f = result["freshness"]
    assert {"stale", "stale_reasons", "session_status", "last_message_at", "checked_at", "timezone"} <= set(f)
    for c in every_cited_message(result):
        assert c["sender"] and c["sent_at_local"] and c["sent_at_utc"] and c["chat"] and c["id"]
    text = render(result)
    assert text.split("\n")[0].startswith(("DATA CURRENT", "DATA STALE"))
    for c in every_cited_message(result):
        assert "[%s | %s | %s]" % (c["sent_at_local"], c["chat"], c["sender"]) in text


# ---- freshness ------------------------------------------------------------------------------------------------------------
def test_freshness_is_current_when_working_with_no_open_gap(seed):
    seed.say(OPS, MAYA, "hello", NOW - 600)
    f = seed.brain.freshness()
    assert f["stale"] is False and f["stale_reasons"] == [] and f["session_status"] == "WORKING"
    assert f["last_message_at"] == "2026-12-14 17:50 Asia/Manila"


@pytest.mark.parametrize("status", ["FAILED", "STOPPED", "SCAN_QR_CODE", "STARTING"])
def test_freshness_is_stale_whenever_the_session_is_not_working(env, status):
    s = Seed(env, status=None)
    s.ing.handle_event(status_event("WORKING", NOW - 7200))
    s.ing.handle_event(status_event(status, NOW - 3600))
    f = s.brain.freshness()
    assert f["stale"] is True and f["session_status"] == status and status in f["stale_reasons"][0]
    s.ing.close()


def test_freshness_stays_stale_after_working_returns_until_the_gap_is_backfilled(env):
    s = Seed(env, status=None)
    s.ing.handle_event(status_event("WORKING", NOW - 7200))
    s.ing.handle_event(status_event("FAILED", NOW - 3600))
    s.ing.handle_event(status_event("WORKING", NOW - 1800))
    f = s.brain.freshness()
    assert f["stale"] is True and f["session_status"] == "WORKING" and "back-fill" in f["stale_reasons"][0]
    gid = rows(env, "select id from gaps")[0][0]
    with env.admin() as c:
        c.execute("update gaps set backfilled_at = now() where id = %s", (gid,))
    assert s.brain.freshness()["stale"] is False
    s.ing.close()


def test_freshness_is_stale_when_no_status_was_ever_received(env):
    s = Seed(env, status=None)
    f = s.brain.freshness()
    assert f["stale"] is True and "no session status" in f["stale_reasons"][0] and f["last_message_at"] is None
    s.ing.close()


def test_every_tool_result_carries_the_stale_marker_as_its_first_line(env):
    s = Seed(env, status=None)
    s.ing.handle_event(status_event("FAILED", NOW - 60))
    s.say(OPS, MAYA, "Marco, can you check the quote?", NOW - 3000)
    for result in (s.brain.what_did_i_miss("today"), s.brain.who_is_waiting_on_me(), s.brain.open_tasks(), s.brain.search_project("quote"),
                   s.brain.needs_attention()):
        assert render(result).startswith("DATA STALE: the WhatsApp session is FAILED")
        assert result["freshness"]["stale"] is True
    s.ing.close()


# ---- what did I miss -----------------------------------------------------------------------------------------------------
def test_what_did_i_miss_lists_other_peoples_messages_since_the_time_with_sender_and_local_time(seed):
    seed.say(OPS, MAYA, "Roof photos are uploaded", epoch(2026, 12, 14, 1, 30))            # 09:30 Manila today
    seed.say(OPS, OWNER, "Thanks Maya", epoch(2026, 12, 14, 1, 45))
    seed.say(DESIGN, LUIS, "Logo v2 is in the folder", epoch(2026, 12, 14, 6, 5))           # 14:05 Manila
    seed.say(OPS, NINA, "yesterday's note", epoch(2026, 12, 13, 15, 0))                     # 23:00 Manila yesterday
    r = seed.brain.what_did_i_miss("today")
    check_contract(r)
    assert [(m["sender"], m["sent_at_local"], m["text"]) for m in r["messages"]] == [
        ("Maya Santos", "2026-12-14 09:30 Asia/Manila", "Roof photos are uploaded"),
        ("Luis Reyes", "2026-12-14 14:05 Asia/Manila", "Logo v2 is in the folder")]
    assert r["per_chat"] == {"Ops Crew": 1, "Design Team": 1} and r["message_count"] == 2


def test_the_stored_time_is_utc_as_delivered_and_only_the_answer_is_in_the_owner_zone(seed, env):
    seed.say(OPS, MAYA, "x", epoch(2026, 12, 14, 1, 30))
    assert rows(env, "select to_char(sent_at at time zone 'UTC', 'YYYY-MM-DD HH24:MI') from messages")[0][0] == "2026-12-14 01:30"
    assert seed.brain.what_did_i_miss("today")["messages"][0]["sent_at_utc"].startswith("2026-12-14T01:30:00")


@pytest.mark.parametrize("since, expected", [("today", ["b", "c"]), ("yesterday", ["a", "b", "c"]), ("3h", ["c"]), ("2d", ["a", "b", "c"]),
                                             ("2026-12-14", ["b", "c"]), ("2026-12-14T17:00", ["c"])])
def test_what_did_i_miss_since_forms(seed, since, expected):
    seed.say(OPS, MAYA, "a", epoch(2026, 12, 13, 5, 0))           # yesterday 13:00 Manila
    seed.say(OPS, MAYA, "b", epoch(2026, 12, 14, 0, 30))          # today 08:30 Manila
    seed.say(OPS, MAYA, "c", epoch(2026, 12, 14, 9, 0))           # today 17:00 Manila, one hour before NOW
    assert [m["text"] for m in seed.brain.what_did_i_miss(since)["messages"]] == expected


def test_an_unreadable_since_is_a_clear_error(seed):
    with pytest.raises(ValueError, match="cannot read"):
        seed.brain.what_did_i_miss("sometime soon")


def test_messages_from_an_unapproved_chat_never_appear_even_if_a_row_is_forced_in(seed, env):
    with env.admin() as c:
        c.execute("insert into messages (msg_id, chat_id, sender_id, sender_name, from_me, body, ts_raw, sent_at, source) "
                  "values ('x1', %s, %s, 'Maya', false, 'secret family plan', %s, to_timestamp(%s), 'webhook')", (FAMILY, MAYA, NOW - 60, NOW - 60))
    seed.say(OPS, MAYA, "work stuff", NOW - 30)
    for r in (seed.brain.what_did_i_miss("today"), seed.brain.search_project("secret"), seed.brain.needs_attention()):
        assert "secret family plan" not in render(r)
    assert seed.brain.freshness()["last_message_at"] == "2026-12-14 17:59 Asia/Manila"


# ---- who is waiting on me --------------------------------------------------------------------------------------------------
def test_a_question_that_names_the_owner_is_waiting_until_the_owner_writes_in_that_chat(seed):
    seed.say(OPS, MAYA, "Marco, did the supplier confirm Friday?", NOW - 7200)
    r = seed.brain.who_is_waiting_on_me()
    check_contract(r)
    assert [(p["person"], p["waiting_count"]) for p in r["people"]] == [("Maya Santos", 1)]
    seed.say(OPS, OWNER, "yes they did", NOW - 600)
    assert seed.brain.who_is_waiting_on_me()["people"] == []


def test_a_reply_in_another_chat_does_not_answer_a_question_here(seed):
    seed.say(OPS, MAYA, "Marco can you approve the invoice?", NOW - 7200)
    seed.say(DESIGN, OWNER, "ok", NOW - 600)
    assert len(seed.brain.who_is_waiting_on_me()["people"]) == 1


def test_a_message_that_does_not_name_the_owner_or_ask_anything_is_not_waiting(seed):
    seed.say(OPS, MAYA, "The shipment arrived", NOW - 600)                     # statement, no name
    seed.say(OPS, LUIS, "Nina, can you send the quote?", NOW - 500)           # asks, but not the owner
    seed.say(OPS, NINA, "Marco is on the way", NOW - 400)                     # names the owner, no ask
    assert seed.brain.who_is_waiting_on_me()["people"] == []


def test_a_mention_by_number_names_the_owner(seed):
    seed.say(OPS, LUIS, "@639000000001 please confirm the date", NOW - 600)
    assert [p["person"] for p in seed.brain.who_is_waiting_on_me()["people"]] == ["Luis Reyes"]


def test_the_owner_argument_can_be_a_name_or_an_id_and_changes_who_is_asked(seed):
    seed.say(OPS, MAYA, "Luis, can you review the draft?", NOW - 600)
    assert seed.brain.who_is_waiting_on_me()["people"] == []
    r = seed.brain.who_is_waiting_on_me(owner="Luis")
    assert [p["person"] for p in r["people"]] == ["Maya Santos"]


def test_messages_older_than_the_window_are_not_listed_but_an_old_owner_reply_still_counts(seed):
    seed.say(OPS, MAYA, "Marco, are we on for tomorrow?", epoch(2026, 11, 1, 3, 0))       # six weeks ago
    assert seed.brain.who_is_waiting_on_me(days=14)["people"] == []
    assert len(seed.brain.who_is_waiting_on_me(days=90)["people"]) == 1
    seed.say(OPS, OWNER, "yes", epoch(2026, 11, 2, 3, 0))                                  # the owner answered back then
    assert seed.brain.who_is_waiting_on_me(days=90)["people"] == []


def test_people_are_grouped_and_ordered_by_who_has_waited_longest(seed):
    seed.say(OPS, LUIS, "Marco please call me", NOW - 600)
    seed.say(DESIGN, MAYA, "Marco can you look at this?", NOW - 9000)
    seed.say(DESIGN, MAYA, "Marco, also the budget?", NOW - 8000)
    people = seed.brain.who_is_waiting_on_me()["people"]
    assert [(p["person"], p["waiting_count"]) for p in people] == [("Maya Santos", 2), ("Luis Reyes", 1)]


# ---- open tasks -------------------------------------------------------------------------------------------------------------
def test_a_request_naming_a_person_is_that_persons_open_task_until_they_say_done(seed):
    seed.say(OPS, LUIS, "morning all", NOW - 8000)                  # a name is only known for someone who has written in the chat
    seed.say(OPS, OWNER, "Luis, please send the revised quote today", NOW - 7000)
    seed.say(OPS, MAYA, "todo: book the site visit", NOW - 6000)
    r = seed.brain.open_tasks()
    check_contract(r)
    assert sorted((t["assignee"], t["message"]["text"]) for t in r["tasks"]) == [
        ("Luis Reyes", "Luis, please send the revised quote today"), ("unassigned", "todo: book the site visit")]
    seed.say(OPS, LUIS, "quote sent", NOW - 3000)                                  # Luis says sent: his task closes
    assert [t["assignee"] for t in seed.brain.open_tasks()["tasks"]] == ["unassigned"]
    seed.say(OPS, NINA, "site visit booked, done", NOW - 2000)                    # anyone else's done closes the unassigned one
    assert seed.brain.open_tasks()["tasks"] == []


def test_a_done_message_closes_only_the_latest_open_task_of_that_person(seed):
    seed.say(OPS, LUIS, "hello", NOW - 9500)
    seed.say(OPS, OWNER, "Luis please draft the contract", NOW - 9000)
    seed.say(OPS, OWNER, "Luis please also update the schedule", NOW - 8000)
    seed.say(OPS, LUIS, "done", NOW - 100)
    tasks = seed.brain.open_tasks()["tasks"]
    assert [t["message"]["text"] for t in tasks] == ["Luis please draft the contract"]


def test_a_task_assigned_by_at_number_or_to_the_owner_alias_is_found(seed):
    seed.say(OPS, LUIS, "hi", NOW - 5500)
    seed.say(OPS, MAYA, "please send me the photos @639000000003", NOW - 5000)
    seed.say(OPS, LUIS, "Marco we need to decide on the vendor", NOW - 4000)
    assignees = {t["message"]["text"]: t["assignee"] for t in seed.brain.open_tasks()["tasks"]}
    assert assignees["please send me the photos @639000000003"] == "Luis Reyes"
    assert assignees["Marco we need to decide on the vendor"] == "you (owner)"


def test_a_plain_statement_is_never_a_task(seed):
    seed.say(OPS, MAYA, "The supplier moved the delivery to Friday", NOW - 600)
    assert seed.brain.open_tasks()["tasks"] == []


def test_the_task_window_is_respected(seed):
    seed.say(OPS, MAYA, "please renew the domain", epoch(2026, 10, 1, 3, 0))
    assert seed.brain.open_tasks(days=30)["tasks"] == []
    assert len(seed.brain.open_tasks(days=120)["tasks"]) == 1


# ---- search -----------------------------------------------------------------------------------------------------------------------
def test_full_text_search_finds_words_phrases_and_respects_dates_inclusively(seed):
    seed.say(OPS, MAYA, "The Harbour Street roof needs flashing", epoch(2026, 12, 8, 2, 0))        # 10:00 Manila on the 8th
    seed.say(DESIGN, LUIS, "Harbour Street mockup attached", epoch(2026, 12, 10, 4, 0))
    seed.say(OPS, NINA, "Quote for Elm Avenue", epoch(2026, 12, 11, 4, 0))
    r = seed.brain.search_project("harbour")
    check_contract(r)
    assert [h["text"] for h in r["hits"]] == ["Harbour Street mockup attached", "The Harbour Street roof needs flashing"]    # newest first
    assert [h["sender"] for h in r["hits"]] == ["Luis Reyes", "Maya Santos"]
    assert [h["text"] for h in seed.brain.search_project('"street roof"')["hits"]] == ["The Harbour Street roof needs flashing"]
    assert [h["text"] for h in seed.brain.search_project("harbour -mockup")["hits"]] == ["The Harbour Street roof needs flashing"]
    assert [h["text"] for h in seed.brain.search_project("harbour", from_date="2026-12-09")["hits"]] == ["Harbour Street mockup attached"]
    assert [h["text"] for h in seed.brain.search_project("harbour", to_date="2026-12-08")["hits"]] == ["The Harbour Street roof needs flashing"]
    assert [h["text"] for h in seed.brain.search_project("harbour", from_date="2026-12-08", to_date="2026-12-10")["hits"]] == [
        "Harbour Street mockup attached", "The Harbour Street roof needs flashing"]
    assert seed.brain.search_project("nothingmatches")["hits"] == []


def test_search_uses_the_gin_index_on_the_tsvector_column(seed, env):
    with env.admin() as c:
        c.execute("set enable_seqscan = off")
        plan = "\n".join(r[0] for r in c.execute("explain select msg_id from messages where tsv @@ websearch_to_tsquery('simple', 'harbour')"))
    assert "messages_tsv_gin" in plan


def test_search_with_an_empty_term_is_an_error(seed):
    with pytest.raises(ValueError):
        seed.brain.search_project("  ")


# ---- needs attention --------------------------------------------------------------------------------------------------------------
def test_needs_attention_merges_waiting_questions_and_tasks_assigned_to_the_owner(seed):
    seed.say(OPS, MAYA, "Marco, can you confirm the venue?", NOW - 5000)               # waiting
    seed.say(DESIGN, LUIS, "Marco please sign off the logo", NOW - 4000)               # waiting AND a task for the owner
    seed.say(DESIGN, NINA, "Luis please resize it", NOW - 3000)                        # a task, but not the owner's
    r = seed.brain.needs_attention()
    check_contract(r)
    assert [i["message"]["text"] for i in r["items"]] == ["Marco, can you confirm the venue?", "Marco please sign off the logo"]
    assert len(r["items"][1]["reasons"]) == 2
    assert r["item_count"] == 2


def test_fetch_returns_the_message_with_its_neighbours_and_refuses_an_unknown_id(seed):
    mid = seed.say(OPS, MAYA, "middle", NOW - 600)
    seed.say(OPS, LUIS, "after", NOW - 500)
    seed.say(DESIGN, NINA, "other chat", NOW - 550)
    r = seed.brain.fetch_message(mid)
    assert r["target"]["sender"] == "Maya Santos" and [c["text"] for c in r["context"]] == ["middle", "after"]
    with pytest.raises(ValueError):
        seed.brain.fetch_message("nope")


def test_the_brain_refuses_to_start_without_a_reader_dsn(env):
    with pytest.raises(ValueError, match="reader dsn"):
        Brain(env.settings(reader_dsn=""))
