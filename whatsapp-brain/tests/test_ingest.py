"""The write side against a real Postgres: what is stored, what is dropped, what a repeat changes (nothing), and what a status event does."""
import pytest

from wb_helpers import DESIGN, FAMILY, LUIS, MAYA, OPS, OWNER, APPROVED, epoch, group_message, rows, status_event
from wabrain.ingest import Ingest

T = epoch(2026, 12, 14, 1, 30)           # 09:30 in Manila


@pytest.fixture
def ing(env):
    i = Ingest(env.admin_dsn, APPROVED, schema=env.schema, clock=lambda: float(T + 60))
    i.sync_approved()
    yield i
    i.close()


def test_an_approved_group_message_is_stored_with_sender_name_and_time_as_delivered(ing, env):
    assert ing.handle_event(group_message(OPS, MAYA, "Maya Santos", "Roof photos are in the folder", T, "A1"))["result"] == "stored"
    r = rows(env, "select msg_id, chat_id, sender_id, sender_name, from_me, body, ts_raw, sent_at, source from messages")[0]
    assert r[0] == "false_%s_A1_%s" % (OPS, MAYA)
    assert (r[1], r[2], r[3], r[4], r[5], r[6]) == (OPS, MAYA, "Maya Santos", False, "Roof photos are in the folder", float(T))
    assert int(r[7].timestamp()) == T and r[7].utcoffset().total_seconds() == 0          # stored as the same instant, in UTC
    assert r[8] == "webhook"


def test_the_sender_is_the_participant_never_the_group(ing, env):
    ing.handle_event(group_message(OPS, LUIS, "Luis", "ok", T, "A2"))
    assert rows(env, "select sender_id from messages")[0][0] == LUIS


def test_a_group_message_without_a_participant_has_no_sender_rather_than_a_guessed_one(ing, env):
    ev = group_message(OPS, LUIS, "Luis", "ok", T, "A3")
    del ev["payload"]["participant"]
    ing.handle_event(ev)
    assert rows(env, "select sender_id from messages")[0][0] is None


def test_our_own_group_message_carries_the_account_and_reads_the_group_from_to(ing, env):
    ing.handle_event(group_message(OPS, OWNER, "Owner", "On it", T, "A4", from_me=True))
    r = rows(env, "select chat_id, sender_id, from_me from messages")[0]
    assert r == (OPS, OWNER, True)


def test_an_unapproved_group_is_dropped_counted_and_never_touches_the_database():
    # The dsn points at nothing. If the drop happened after a database call this would raise.
    ing = Ingest("postgresql://nobody@127.0.0.1:1/none", APPROVED, schema="nope")
    for i in range(3):
        assert ing.handle_event(group_message(FAMILY, MAYA, "Maya", "mum's birthday", T + i, "F%d" % i))["result"] == "dropped_unapproved"
    assert ing.counters["dropped_unapproved"] == 3 and ing.counters["stored"] == 0
    assert ing._conn is None                                                      # no connection was ever opened


def test_a_one_to_one_chat_is_dropped_even_when_it_looks_like_a_message(ing, env):
    ev = group_message(OPS, MAYA, "Maya", "hi", T, "D1")
    ev["payload"].update({"from": "111111111111111@lid", "to": OWNER})
    ev["payload"].pop("participant")
    assert ing.handle_event(ev)["result"] == "dropped_unapproved"
    assert rows(env, "select count(*) from messages")[0][0] == 0


def test_a_repeated_delivery_changes_nothing_even_if_the_repeat_says_something_else(ing, env):
    first = group_message(OPS, MAYA, "Maya", "original", T, "R1")
    ing.handle_event(first)
    before = rows(env, "select * from messages")
    again = group_message(OPS, MAYA, "Maya Renamed", "tampered", T + 500, "R1")
    again["payload"]["id"] = first["payload"]["id"]
    assert ing.handle_event(again)["result"] == "duplicate"
    assert ing.handle_event(first)["result"] == "duplicate"
    assert rows(env, "select * from messages") == before
    assert ing.counters["stored"] == 1 and ing.counters["duplicate"] == 2


def test_message_and_message_any_for_one_id_store_once(ing, env):
    a = group_message(OPS, MAYA, "Maya", "same", T, "R2")
    b = dict(a, event="message.any")
    ing.handle_event(a)
    ing.handle_event(b)
    assert rows(env, "select count(*) from messages")[0][0] == 1


def test_timestamps_keep_their_fraction_and_the_owner_zone_is_not_applied_at_write_time(ing, env):
    ev = group_message(OPS, MAYA, "Maya", "x", T, "T1")
    ev["payload"]["timestamp"] = T + 0.853
    ing.handle_event(ev)
    r = rows(env, "select ts_raw, sent_at from messages")[0]
    assert r[0] == T + 0.853 and abs(r[1].timestamp() - (T + 0.853)) < 1e-3
    assert str(r[1].tzinfo) in ("UTC", "datetime.timezone.utc") or r[1].utcoffset().total_seconds() == 0


@pytest.mark.parametrize("mutate", [
    lambda p: p.pop("id"), lambda p: p.update(id=""), lambda p: p.update(id=5), lambda p: p.pop("timestamp"),
    lambda p: p.update(timestamp="1700000000"), lambda p: p.update(timestamp=True), lambda p: p.update(timestamp=None),
])
def test_a_message_without_a_usable_id_or_timestamp_is_rejected_not_stored_not_raised(ing, env, mutate):
    ev = group_message(OPS, MAYA, "Maya", "x", T, "B1")
    mutate(ev["payload"])
    assert ing.handle_event(ev)["result"] == "rejected_shape"
    assert rows(env, "select count(*) from messages")[0][0] == 0


@pytest.mark.parametrize("junk", [None, 5, "text", [], {}, {"event": 5}, {"event": "message"}, {"event": "message", "payload": []},
                                  {"event": "session.status", "payload": {}}, {"event": "session.status", "payload": {"status": 5}}])
def test_junk_events_never_raise(ing, junk):
    assert ing.handle_event(junk)["result"] in ("rejected_shape", "ignored_event")


def test_other_documented_events_are_ignored_and_counted(ing):
    assert ing.handle_event({"event": "message.reaction", "payload": {}})["result"] == "ignored_event"
    assert ing.counters["ignored_event"] == 1


def test_a_media_message_without_a_caption_is_kept_as_media_with_an_empty_body(ing, env):
    ev = group_message(OPS, MAYA, "Maya", "", T, "M9")
    ev["payload"]["hasMedia"] = True
    ing.handle_event(ev)
    assert rows(env, "select body, has_media from messages")[0] == ("", True)


# ---- session status and gaps ------------------------------------------------------------------------------------------
def gaps(env):
    return rows(env, "select id, reason, backfilled_at from gaps order by id")


def test_a_failed_session_opens_one_gap_and_a_second_failure_does_not_open_another(ing, env):
    ing.handle_event(status_event("WORKING", T))
    assert gaps(env) == []
    ing.handle_event(status_event("FAILED", T + 10))
    ing.handle_event(status_event("STOPPED", T + 20))
    g = gaps(env)
    assert len(g) == 1 and g[0][1] == "session FAILED" and g[0][2] is None


@pytest.mark.parametrize("status", ["FAILED", "STOPPED", "SCAN_QR_CODE"])
def test_each_documented_not_working_status_opens_a_gap(ing, env, status):
    ing.handle_event(status_event("WORKING", T))
    ing.handle_event(status_event(status, T + 5))
    assert len(gaps(env)) == 1


def test_working_after_a_gap_asks_for_a_backfill_of_that_gap(ing, env):
    ing.handle_event(status_event("WORKING", T))
    ing.handle_event(status_event("FAILED", T + 10))
    out = ing.handle_event(status_event("WORKING", T + 30))
    assert out["result"] == "status" and out["backfill_gap"] == gaps(env)[0][0]
    again = ing.handle_event(status_event("WORKING", T + 31))                       # WAHA may repeat WORKING; the same gap comes back
    assert again["backfill_gap"] == gaps(env)[0][0]


def test_working_with_no_gap_asks_for_nothing(ing):
    assert ing._status(status_event("WORKING", T))["backfill_gap"] is None


def test_an_older_status_event_arriving_late_does_not_overwrite_a_newer_one(ing, env):
    ing.handle_event(status_event("WORKING", T + 100))
    assert ing._status(status_event("FAILED", T + 50))["result"] == "status_older_than_known"
    assert rows(env, "select status from session_state")[0][0] == "WORKING"
    assert gaps(env) == []


def test_catchup_gap_starts_at_the_last_thing_known_and_a_fresh_database_imports_nothing_by_default(ing, env):
    assert ing.open_catchup_gap() is None
    ing.handle_event(group_message(OPS, MAYA, "Maya", "x", T, "C1"))
    gid = ing.open_catchup_gap()
    assert gid is not None and ing.open_catchup_gap() == gid                       # a second call reuses the open gap
    assert rows(env, "select reason from gaps")[0][0] == "receiver restart"
    assert int(rows(env, "select started_at from gaps")[0][0].timestamp()) == T


def test_a_fresh_database_can_import_recent_history_when_asked(ing, env):
    gid = ing.open_catchup_gap(initial_days=7)
    assert gid is not None and rows(env, "select reason from gaps")[0][0] == "initial import"


def test_approved_list_sync_writes_labels_and_removes_a_chat_that_is_no_longer_approved(env):
    i = Ingest(env.admin_dsn, {OPS: "Ops Crew", DESIGN: "Design Team"}, schema=env.schema)
    i.sync_approved()
    assert dict(rows(env, "select chat_id, label from approved_chats")) == {OPS: "Ops Crew", DESIGN: "Design Team"}
    j = Ingest(env.admin_dsn, {OPS: "Ops"}, schema=env.schema)
    j.sync_approved()
    assert dict(rows(env, "select chat_id, label from approved_chats")) == {OPS: "Ops"}
    i.close(), j.close()
