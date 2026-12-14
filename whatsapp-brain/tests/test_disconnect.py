"""Disconnect handling end to end on real sockets: the stand-in is killed, messages happen while it is down, it comes back, and the
back-fill must leave the database equal to what was said in the approved groups: nothing lost, nothing doubled, nothing from elsewhere."""
import pytest

from wb_helpers import APPROVED, DESIGN, FAMILY, LUIS, MAYA, NINA, OPS, OWNER, Stack, epoch, rows, wait_until
from wabrain.backfill import Backfiller

T = epoch(2026, 12, 14, 8, 0)             # the same instant the Stack's fake clock starts at, so message times and event times agree


def approved_truth(stack):
    """What was said in the approved groups, by id, straight from the world: the oracle."""
    return {m["payload"]["id"]: m["payload"] for m in stack.world.messages if m["chat"] in stack.approved}


def stored(stack):
    return {r[0]: r for r in rows(stack.env, "select msg_id, body, sender_id, sender_name, ts_raw from messages")}


def gap_rows(stack):
    return rows(stack.env, "select reason, backfilled_at, fetched, inserted, duplicates, last_error from gaps order by id")


def settled(stack):
    return lambda: not rows(stack.env, "select 1 from gaps where backfilled_at is null") and stack.state() == "WORKING"


@pytest.fixture
def stack(env):
    s = Stack(env).up()
    yield s
    s.down()


def say_some(stack, start, n, chat=OPS, prefix="m"):
    for i in range(n):
        stack.clock.t = max(stack.clock.t, start + i * 7)                     # time moves forward with the messages
        stack.standin.say(chat, [MAYA, LUIS, NINA][i % 3], ["Maya Santos", "Luis Reyes", "Nina Cruz"][i % 3], "%s%d" % (prefix, i), start + i * 7,
                          msg_id="%s%d" % (prefix.upper(), i))


def test_kill_the_standin_send_while_down_bring_it_back_and_nothing_is_lost_or_doubled(stack):
    say_some(stack, T, 3)
    assert len(stored(stack)) == 3
    stack.kill_standin()
    say_some(stack, T + 100, 4, prefix="down")                       # these happen in WhatsApp while WAHA is dead: no webhook, no REST
    say_some(stack, T + 120, 2, chat=DESIGN, prefix="dz")
    assert len(stored(stack)) == 3
    assert stack.brain.freshness()["session_status"] == "WORKING"    # a hard kill sends no FAILED, so the receiver cannot know yet
    stack.clock.t += 60
    stack.restart_standin()                                          # STARTING then WORKING are delivered to the receiver
    wait_until(settled(stack), what="back-fill")
    truth = approved_truth(stack)
    got = stored(stack)
    assert set(got) == set(truth) and len(got) == 9
    for mid, row in got.items():
        assert row[1] == truth[mid]["body"] and row[2] == truth[mid].get("participant") and row[4] == truth[mid]["timestamp"]
    assert rows(stack.env, "select count(*) from messages where source = 'backfill'")[0][0] == 6
    assert stack.standin.sent_attempts == []


def test_a_long_silent_outage_is_back_filled_from_the_last_thing_heard_not_from_the_restart(stack):
    say_some(stack, T, 2)
    stack.kill_standin()
    say_some(stack, T + 100, 3, prefix="down")                       # an hour before WAHA is brought back, far outside the 120 s overlap
    stack.clock.t = T + 3700
    stack.restart_standin()
    wait_until(settled(stack), what="back-fill")
    assert len(stored(stack)) == 5 and set(stored(stack)) == set(approved_truth(stack))
    opened = rows(stack.env, "select started_at from gaps order by id desc limit 1")[0][0]
    assert opened.timestamp() < T + 100                                # the gap starts at the last event heard, not at the restart


def test_a_receiver_that_saw_the_standin_die_marks_the_data_stale_until_the_backfill_is_done(stack):
    stack.standin.set_status("FAILED")
    f = stack.brain.freshness()
    assert f["stale"] is True and f["session_status"] == "FAILED" and "FAILED" in f["stale_reasons"][0]
    say_some(stack, T + 50, 3, prefix="x")                           # delivered nowhere: the session is not WORKING
    assert stored(stack) == {}
    stack.standin.status = "WORKING"                                 # WAHA recovered, but the receiver has not heard yet
    assert stack.brain.freshness()["stale"] is True                  # still stale: the gap is open
    stack.standin.set_status("WORKING")
    wait_until(settled(stack), what="back-fill")
    f = stack.brain.freshness()
    assert f["stale"] is False and f["open_gap_since"] is None and f["last_message_at"]
    assert len(stored(stack)) == 3


def test_stopped_then_working_also_backfills_and_a_gap_row_records_what_happened(stack):
    stack.standin.set_status("STOPPED")
    say_some(stack, T + 10, 2, prefix="s")
    stack.standin.set_status("WORKING")
    wait_until(settled(stack), what="back-fill")
    g = gap_rows(stack)[-1]                                          # the first gap is the start-up one (STARTING)
    assert g[0] == "session STOPPED" and g[1] is not None
    assert g[3] == 2 and g[5] is None


@pytest.mark.parametrize("order", ["desc", "asc"])
def test_backfill_pages_through_more_messages_than_one_page_in_either_order(env, order):
    s = Stack(env, order=order, page_limit=5).up()
    try:
        s.standin.set_status("FAILED")
        say_some(s, T, 13, prefix="p")                               # 13 messages, 5 per page
        before = len(s.standin.rest_calls)                           # the start-up gap made its own (empty) calls already
        s.standin.set_status("WORKING")
        wait_until(settled(s), what="back-fill")
        assert len(stored(s)) == 13
        calls = [c for c in s.standin.rest_calls[before:] if c["chat"] == OPS]
        assert [c["limit"] for c in calls] == [5, 5, 5]
        assert sorted(c["offset"] for c in calls) == [0, 5, 10]
    finally:
        s.down()


def test_a_message_the_webhook_already_delivered_is_not_stored_again_by_the_backfill(stack):
    say_some(stack, T, 4)
    stack.standin.set_status("FAILED")
    say_some(stack, T + 100, 2, prefix="late")
    stack.standin.set_status("WORKING")
    wait_until(settled(stack), what="back-fill")
    g = gap_rows(stack)[-1]
    assert len(stored(stack)) == 6 and g[3] == 2 and g[4] >= 4              # 2 new; the 4 already stored came back as duplicates
    assert rows(stack.env, "select count(*) from messages")[0][0] == 6


def test_a_second_back_fill_of_the_same_window_changes_nothing(stack):
    stack.standin.set_status("FAILED")
    say_some(stack, T, 5)
    stack.standin.set_status("WORKING")
    wait_until(settled(stack), what="back-fill")
    before = rows(stack.env, "select * from messages order by msg_id")
    gid = rows(stack.env, "select max(id) from gaps")[0][0]
    assert stack.backfiller.run(gid) == {"skipped": True, "gap": gid}                     # a finished gap is not claimed again
    stack.ingest.open_catchup_gap()                                                       # a new gap over the same time...
    gid2 = rows(stack.env, "select max(id) from gaps")[0][0]
    out = stack.backfiller.run(gid2)
    assert out["inserted"] == 0 and out["duplicates"] == 5
    assert rows(stack.env, "select * from messages order by msg_id") == before


def test_a_message_in_the_overlap_before_the_gap_that_the_webhook_never_delivered_is_recovered(stack):
    # sent 30 seconds before WAHA said FAILED, but never delivered: the back-fill window starts 120 s before the gap
    stack.world.say(OPS, MAYA, "Maya Santos", "last words before it dropped", stack.clock.t - 30, msg_id="EDGE")
    stack.standin.set_status("FAILED")
    stack.clock.t += 60
    stack.standin.set_status("WORKING")
    wait_until(settled(stack), what="back-fill")
    assert [r[1] for r in stored(stack).values()] == ["last words before it dropped"]


def test_a_failed_backfill_leaves_the_gap_open_and_data_stale_and_the_next_working_event_retries(stack):
    stack.standin.set_status("FAILED")
    say_some(stack, T, 3, prefix="r")
    stack.kill_standin()                                             # WAHA vanishes before the receiver can ask
    stack.standin.status = "WORKING"
    stack.ingest.handle_event({"event": "session.status", "session": "default", "timestamp": int((stack.clock.t + 5) * 1000),
                               "payload": {"status": "WORKING"}})
    gid = rows(stack.env, "select id from gaps where backfilled_at is null")[0][0]
    out = stack.backfiller.run(gid)
    assert "error" in out and "unreachable" in out["error"]
    g = gap_rows(stack)[-1]
    assert g[1] is None and "unreachable" in g[5]
    f = stack.brain.freshness()
    assert f["stale"] is True and "back-fill" in " ".join(f["stale_reasons"]) and "unreachable" in " ".join(f["stale_reasons"])
    stack.clock.t += 30                                              # WAHA's next status events are newer than the one posted above
    stack.restart_standin()
    wait_until(settled(stack), what="retry back-fill")
    assert len(stored(stack)) == 3 and gap_rows(stack)[-1][5] is None


def test_a_receiver_restart_catches_up_from_the_last_thing_it_knew(env):
    s = Stack(env).up()
    try:
        say_some(s, T, 2)
        s.standin.retries = 1                                        # a refused connection takes about 2 s on Windows; one try per event is enough here
        s.receiver.stop()                                            # the receiver is down; its webhooks fail
        say_some(s, T + 100, 3, prefix="gone")
        assert len(stored(s)) == 2
        from wabrain.webhook import create_app
        s.receiver.app = create_app(s.ingest, s.backfiller, "test-hmac-key", catchup_on_start=True)
        s.receiver.start()
        wait_until(lambda: len(stored(s)) == 5 and not rows(env, "select 1 from gaps where backfilled_at is null"), what="catch-up")
        assert rows(env, "select reason from gaps order by id desc")[0][0] == "receiver restart"       # only the receiver restarted
    finally:
        s.down()


def test_an_unapproved_group_stays_out_through_a_backfill_even_if_the_server_would_hand_it_over(stack):
    stack.standin.set_status("FAILED")
    say_some(stack, T, 2, chat=FAMILY, prefix="fam")
    say_some(stack, T + 50, 2, prefix="ops")
    stack.standin.set_status("WORKING")
    wait_until(settled(stack), what="back-fill")
    assert {r[0] for r in rows(stack.env, "select distinct chat_id from messages")} == {OPS}
    assert all(c["chat"] != FAMILY for c in stack.standin.rest_calls)                  # it never even asked about that chat
