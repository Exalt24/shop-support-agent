"""A WAHA killed without a word: the watchdog's read-only probe must turn the silence into a stale flag, and the return into a back-fill."""
import pytest

from test_disconnect import T, approved_truth, say_some, settled, stored
from wb_helpers import DESIGN, Stack, rows, wait_until
from wabrain.watchdog import Watchdog


@pytest.fixture
def stack(env):
    s = Stack(env).up()
    s.dog = Watchdog(s.ingest, s.waha, s.backfiller, clock=s.clock)          # ticked by hand: no thread, no sleeping
    yield s
    s.down()


def test_a_healthy_session_probes_as_ok_and_records_nothing(stack):
    before = rows(stack.env, "select count(*) from session_events")[0][0]
    assert stack.dog.tick() == "ok" and stack.dog.tick() == "ok"
    assert rows(stack.env, "select count(*) from session_events")[0][0] == before
    assert stack.brain.freshness()["stale"] is False


def test_a_killed_waha_is_noticed_by_the_probe_and_every_answer_goes_stale(stack):
    say_some(stack, T, 2)
    stack.kill_standin()
    assert stack.brain.freshness()["stale"] is False                          # nobody has told the receiver yet
    stack.clock.t += 30
    assert stack.dog.tick() == "outage"
    f = stack.brain.freshness()
    assert f["stale"] is True and f["session_status"] == "UNREACHABLE" and "UNREACHABLE" in f["stale_reasons"][0]
    assert stack.dog.tick() == "ok"                                           # a continuing outage records nothing more
    assert rows(stack.env, "select count(*) from gaps where backfilled_at is null")[0][0] == 1
    assert stack.brain.what_did_i_miss("today")["freshness"]["stale"] is True


def test_the_probe_sees_the_return_when_the_webhook_never_arrives_and_the_backfill_fills_the_gap(stack):
    say_some(stack, T, 3)
    stack.kill_standin()
    stack.clock.t += 30
    assert stack.dog.tick() == "outage"
    say_some(stack, T + 100, 4, prefix="down")
    say_some(stack, T + 130, 2, chat=DESIGN, prefix="dz")
    assert len(stored(stack)) == 3
    stack.standin.retries = 1
    stack.standin.hook_url = "http://127.0.0.1:1/webhook/waha"                # the restarted WAHA cannot reach the receiver
    stack.clock.t += 60
    stack.restart_standin()
    assert stack.state() == "UNREACHABLE"                                     # the receiver heard nothing
    assert stack.dog.tick() == "recovered"
    wait_until(settled(stack), what="back-fill")
    got, truth = stored(stack), approved_truth(stack)
    assert set(got) == set(truth) and len(got) == 9
    assert stack.brain.freshness()["stale"] is False
    assert rows(stack.env, "select count(*) from messages where source = 'backfill'")[0][0] == 6
    assert stack.dog.tick() == "ok"


def test_the_probe_only_reads_and_sends_nothing(stack):
    stack.kill_standin()
    stack.dog.tick()
    stack.restart_standin()
    stack.dog.tick()
    assert stack.standin.sent_attempts == []


def test_nothing_is_recorded_when_waha_was_never_seen_and_is_still_down(env):
    s = Stack(env)                                                            # not started: no session state exists
    s.waha.close()
    from wabrain.backfill import WahaReader
    s.waha = WahaReader("http://127.0.0.1:1", "k")
    dog = Watchdog(s.ingest, s.waha, s.backfiller, clock=s.clock)
    assert dog.tick() == "ok"
    assert rows(env, "select count(*) from session_events")[0][0] == 0
    s.waha.close()
    s.ingest.close()
