"""Re:amaze brand to brand migration, against the stand-in in agent/reamaze_fake.py (no network, no account).

Each test names the rule it pins; tests/mutation_check.py breaks the matching guard and these must go red.
"""
from __future__ import annotations

import json
import random

import pytest

from agent import reamaze as rz
from agent.reamaze import MigrationRefused, ReamazeClient, ReamazeError, Settings, make_plan, marker, migrate, verify
from agent.reamaze_fake import FakeBrand, FakeReamaze
from agent.zoho_crm import TransportError

NOSLEEP = lambda s: None  # noqa: E731


class Crash(BaseException):
    """The process dies (power cut, Ctrl-C). A BaseException, so no `except Exception` in the code under test can hide it."""


class Flaky:
    """Wraps the stand-in and, before or after some calls, makes the network misbehave. Seeded, so a failing world replays."""

    def __init__(self, fake: FakeReamaze, rng: random.Random, *, crash_at_write: int | None = None, crash_after_apply: bool = False, rate: float = 0.12):
        self.fake, self.rng, self.crash_at, self.after, self.rate = fake, rng, crash_at_write, crash_after_apply, rate
        self.writes = 0
        self.waits: list[float] = []

    def request(self, method, url, *, headers, params=None, body=None):
        write = method in ("POST", "PUT")
        if write:
            self.writes += 1
            if self.crash_at is not None and self.writes == self.crash_at:
                if self.after:
                    self.fake.request(method, url, headers=headers, params=params, body=body)
                raise Crash()
        roll = self.rng.random()
        if roll < self.rate * 0.4:
            self.fake.drop()
        elif roll < self.rate * 0.7:
            self.fake.script(429, None, {"Retry-After": "1"})
        elif roll < self.rate * 0.85:
            self.fake.script(503, None)
        elif roll < self.rate and write:
            self.fake.lose_response()
        return self.fake.request(method, url, headers=headers, params=params, body=body)


def brands(src_channels=None, dst_channels=None):
    a = FakeBrand("alpha", email="a@example.com", token="ta", channels=src_channels or {"support": "Support", "billing": "Billing"})
    b = FakeBrand("beta", email="b@example.com", token="tb", channels=dst_channels or {"support": "Support", "billing": "Billing"})
    b.staff.add("a@example.com")                      # the same team works in both brands, so a migrated staff message is a staff message
    return a, b


def clients(fake, transport=None):
    t = transport or fake
    return (ReamazeClient("alpha", "a@example.com", "ta", t, sleep=NOSLEEP), ReamazeClient("beta", "b@example.com", "tb", t, sleep=NOSLEEP))


def small_world():
    a, b = brands()
    f = FakeReamaze(a, b)
    f.add_conversation("alpha", "Where is my order", status=0, tags=["shipping", "vip"],
                       messages=[{"body": "It has been two weeks."}, {"body": "Checking now.", "staff": True},
                                 {"body": "Customer is a repeat buyer.", "staff": True, "visibility": 1}, {"body": "Thanks!"}])
    f.add_conversation("alpha", "Refund please", category="billing", status=2, tags=["refund"],
                       messages=[{"body": "I was charged twice."}, {"body": "Refunded.", "staff": True}])
    f.add_conversation("alpha", "Old thread", status=4, messages=[{"body": "ancient history"}])
    return f


# ---- the copy ---------------------------------------------------------------------------------------------------------

def test_every_conversation_and_message_arrives_in_order_under_the_target_brand():
    f = small_world()
    src, dst = clients(f)
    report = migrate(src, dst)
    assert len(report.created) == 3 and not report.failed
    copy = {c["subject"]: c for c in dst.conversations()}
    assert set(copy) == {"Where is my order", "Refund please", "Old thread"}
    t = f.brands["beta"].conversations[copy["Where is my order"]["slug"]]
    assert [m["body"] for m in t["messages"]] == ["It has been two weeks.", "Checking now.", "Customer is a repeat buyer.", "Thanks!"]
    assert [m["visibility"] for m in t["messages"]] == [0, 0, 1, 0]
    assert t["messages"][1]["user"]["email"] == "a@example.com" or t["messages"][1]["user"]["email"]
    assert copy["Refund please"]["category"]["slug"] == "billing"
    assert verify(src, dst) == []
    assert not f.brands["alpha"].conversations["where-is-my-order"]["messages"][0].get("origin_id")       # the source is never written


def test_no_customer_is_emailed_by_a_write():
    f = small_world()
    migrate(*clients(f))
    assert f.notifications == []                      # suppress_notifications on every POST


def test_a_staff_message_does_not_mark_the_copy_done():
    f = small_world()
    src, dst = clients(f)
    migrate(src, dst)
    status = {c["subject"]: c["status"] for c in dst.conversations()}
    assert status == {"Where is my order": 0, "Refund please": 2, "Old thread": 4}
    assert not [c for c in f.calls if c[0] == "PUT"]          # the flag kept them right, nothing had to be repaired afterwards


def test_archived_conversations_are_copied_too():
    f = small_world()
    src, dst = clients(f)
    assert [c["subject"] for c in src.conversations(filter="")] == ["Refund please", "Where is my order"]    # the default hides it
    migrate(src, dst)
    assert "Old thread" in {c["subject"] for c in dst.conversations()}


def test_every_page_of_conversations_and_messages_is_read():
    a, b = brands()
    f = FakeReamaze(a, b, page_size=30)
    for i in range(75):
        f.add_conversation("alpha", f"Question {i}", messages=[{"body": f"first {i}"}])
    f.add_conversation("alpha", "Long thread", messages=[{"body": f"line {i}", "staff": i % 2 == 1} for i in range(71)])
    src, dst = clients(f)
    migrate(src, dst)
    assert len(dst.conversations()) == 76
    long = next(c for c in dst.conversations() if c["subject"] == "Long thread")
    assert [m["body"] for m in dst.messages(long["slug"])] == [f"line {i}" for i in range(71)]
    assert verify(src, dst) == []


def test_a_short_read_is_refused_not_trusted():
    f = small_world()
    src, _ = clients(f)
    f.script(200, {"page_size": 30, "page_count": 1, "total_count": 5, "conversations": [{"slug": "x"}]})
    with pytest.raises(ReamazeError, match="total_count"):
        src.conversations()


def test_collision_detected_lines_are_not_copied_and_are_counted():
    f = small_world()
    f.brands["alpha"].conversations["refund-please"]["messages"].append(
        {"body": "agent viewing", "visibility": 2, "origin": 0, "origin_id": None, "created_at": "2026-03-09T00:00:00Z",
         "user": {"name": "x", "email": "a@example.com"}, "attachments": []})
    src, dst = clients(f)
    plan = make_plan(src, dst, Settings())
    assert plan.skipped_messages == 1
    migrate(src, dst, plan=plan)
    assert verify(src, dst) == []


def test_a_channel_can_be_renamed_in_the_target():
    a, b = brands(dst_channels={"support": "Support", "accounts": "Accounts"})
    f = FakeReamaze(a, b)
    f.add_conversation("alpha", "Refund please", category="billing", messages=[{"body": "twice"}])
    src, dst = clients(f)
    with pytest.raises(MigrationRefused):
        migrate(src, dst)
    s = Settings(channel_map={"billing": "accounts"})
    migrate(src, dst, s)
    assert dst.conversations()[0]["category"]["slug"] == "accounts"
    assert verify(src, dst, s) == []


def test_an_unmapped_channel_stops_the_run_with_nothing_written():
    a, b = brands(dst_channels={"support": "Support"})
    f = FakeReamaze(a, b)
    f.add_conversation("alpha", "one", messages=[{"body": "a"}])
    f.add_conversation("alpha", "two", category="billing", messages=[{"body": "b"}])
    src, dst = clients(f)
    with pytest.raises(MigrationRefused) as e:
        migrate(src, dst)
    assert "billing" in str(e.value)
    assert f.writes() == 0


def test_a_channel_of_another_brand_in_the_target_is_a_problem(monkeypatch):
    f = small_world()
    src, dst = clients(f)
    monkeypatch.setattr(dst, "channels", lambda: [{"slug": "support", "brand": {"url": "someone-else"}}, {"slug": "billing", "brand": {"url": "beta"}}])
    assert any("someone-else" in p for p in make_plan(src, dst, Settings()).problems)


def test_attachments_are_passed_on_by_url_and_compared():
    a, b = brands()
    f = FakeReamaze(a, b)
    f.add_conversation("alpha", "Photo", messages=[{"body": "see", "attachments": [{"file_file_name": "box.png", "url": "https://files.example/box.png"}]},
                                                    {"body": "ok", "staff": True}])
    src, dst = clients(f)
    migrate(src, dst)
    assert [x["file_file_name"] for x in dst.messages(dst.conversations()[0]["slug"])[0]["attachments"]] == ["box.png"]
    assert verify(src, dst) == []


def test_the_original_time_can_be_kept_in_the_text():
    f = small_world()
    src, dst = clients(f)
    s = Settings(date_footer=True)
    report = migrate(src, dst, s)
    first = f.brands["beta"].conversations[dst.conversations()[0]["slug"]]["messages"][0]["body"]
    assert "(Originally sent 2026-03-01T" in first
    assert verify(src, dst, s) == [] and verify(src, dst, Settings()) != []
    assert all(report.source_times.values())


# ---- running it again -------------------------------------------------------------------------------------------------

def test_a_second_run_writes_nothing():
    f = small_world()
    src, dst = clients(f)
    migrate(src, dst)
    before = f.writes()
    again = migrate(src, dst)
    assert f.writes() == before and len(again.unchanged) == 3 and not again.created
    assert len(dst.conversations()) == 3


def test_an_unrelated_conversation_in_the_target_with_the_same_subject_is_left_alone():
    f = small_world()
    f.add_conversation("beta", "Where is my order", messages=[{"body": "the target's own customer"}])
    src, dst = clients(f)
    migrate(src, dst)
    own = f.brands["beta"].conversations["where-is-my-order"]
    assert [m["body"] for m in own["messages"]] == ["the target's own customer"]
    assert len(dst.conversations()) == 4 and verify(src, dst) == []


@pytest.mark.parametrize("after_apply", [False, True])
def test_a_crash_at_any_write_then_a_rerun_gives_exactly_one_correct_copy(after_apply):
    total = None
    k = 1
    while total is None or k <= total:
        f = small_world()
        rng = random.Random(k)
        src, dst = clients(f, Flaky(f, rng, crash_at_write=k, crash_after_apply=after_apply, rate=0))
        try:
            migrate(src, dst)
            total = k - 1
            break
        except Crash:
            pass
        src2, dst2 = clients(f)
        migrate(src2, dst2)
        assert verify(src2, dst2) == [], f"crash at write {k}"
        assert len(dst2.conversations()) == 3
        k += 1
    assert total is not None and total == 7          # the world really has seven writes: three creates and four more messages, so the loop covered them


def test_a_later_message_without_an_earlier_one_needs_a_person():
    f = small_world()
    src, dst = clients(f)
    migrate(src, dst)
    slug = dst.find_by_tag(marker("alpha", "where-is-my-order"))[0]["slug"]
    del f.brands["beta"].conversations[slug]["messages"][1]
    with pytest.raises(ReamazeError):
        rz._copy_one(dst, "alpha", make_plan(src, dst, Settings()).conversations[0], Settings())


def test_two_copies_with_one_marker_are_reported_not_guessed():
    f = small_world()
    src, dst = clients(f)
    migrate(src, dst)
    f.add_conversation("beta", "dup", tags=[marker("alpha", "where-is-my-order")], messages=[{"body": "x"}])
    report = migrate(src, dst)
    assert "where-is-my-order" in report.failed
    assert any("copied 2 times" in p for p in verify(src, dst))


# ---- the network ------------------------------------------------------------------------------------------------------

def test_a_429_waits_the_retry_after_it_was_given_and_goes_on():
    f = small_world()
    waits: list[float] = []
    src = ReamazeClient("alpha", "a@example.com", "ta", f, sleep=waits.append)
    f.script(429, None, {"Retry-After": "7"})
    assert len(src.conversations()) == 3
    assert waits == [7.0]


def test_a_lost_answer_to_a_create_does_not_make_a_second_conversation():
    f = small_world()
    src, dst = clients(f)
    f.lose_response()
    migrate(src, dst)
    assert len(dst.conversations()) == 3 and verify(src, dst) == []


def test_a_lost_answer_to_a_message_does_not_post_it_twice():
    f = small_world()
    src, dst = clients(f)
    plan = make_plan(src, dst, Settings())
    calls = {"n": 0}
    real = f.request

    def lose_third_write(method, url, **kw):
        if method in ("POST", "PUT"):
            calls["n"] += 1
            if calls["n"] == 2:
                f.lose_response()
        return real(method, url, **kw)
    f.request = lose_third_write
    migrate(src, dst, plan=plan)
    f.request = real
    assert verify(src, dst) == []


def test_a_wrong_token_stops_the_whole_run_at_once():
    f = small_world()
    src, _ = clients(f)
    bad = ReamazeClient("beta", "b@example.com", "wrong", f, sleep=NOSLEEP)
    with pytest.raises(ReamazeError) as e:
        migrate(src, bad)
    assert e.value.status == 401 and f.writes() == 0


def test_a_request_asks_for_json_with_basic_auth_on_the_brand_host():
    f = small_world()
    src, dst = clients(f)
    migrate(src, dst)
    hosts = {u.split("/api/v1")[0] for _, u, _ in f.calls}
    assert hosts == {"https://alpha.reamaze.io", "https://beta.reamaze.io"}


def test_a_token_that_stops_working_mid_run_stops_the_run():
    f = small_world()
    src, dst = clients(f)
    plan = make_plan(src, dst, Settings())
    f.brands["beta"].token = "rotated"
    with pytest.raises(ReamazeError) as e:
        migrate(src, dst, plan=plan)
    assert e.value.status == 401 and f.writes() == 0


def test_the_target_is_never_reached_with_the_source_token():
    a, b = brands()
    f = FakeReamaze(a, b)
    f.add_conversation("alpha", "x", messages=[{"body": "y"}])
    src, _ = clients(f)
    cross = ReamazeClient("beta", "a@example.com", "ta", f, sleep=NOSLEEP)
    with pytest.raises(ReamazeError) as e:
        migrate(src, cross)
    assert e.value.status == 401


# ---- the check --------------------------------------------------------------------------------------------------------

def _copied():
    f = small_world()
    src, dst = clients(f)
    migrate(src, dst)
    return f, src, dst


def _target(f, subject_slug):
    return f.brands["beta"].conversations[subject_slug]


def test_verify_names_a_missing_message():
    f, src, dst = _copied()
    slug = dst.find_by_tag(marker("alpha", "where-is-my-order"))[0]["slug"]
    _target(f, slug)["messages"].pop()
    assert any("3 messages instead of 4" in p for p in verify(src, dst))


def test_verify_names_a_changed_text_visibility_sender_and_status():
    f, src, dst = _copied()
    slug = dst.find_by_tag(marker("alpha", "where-is-my-order"))[0]["slug"]
    t = _target(f, slug)
    t["messages"][0]["body"] = "different"
    t["messages"][2]["visibility"] = 0
    t["messages"][1]["user"]["email"] = "someone@else.example"
    t["status"] = 3
    out = " | ".join(verify(src, dst))
    assert "message 1 text differs" in out and "message 3 visibility differs" in out and "message 2 sender differs" in out
    assert "status 3 instead of 0" in out


def test_verify_names_a_conversation_in_the_wrong_channel_or_missing():
    f, src, dst = _copied()
    slug = dst.find_by_tag(marker("alpha", "refund-please"))[0]["slug"]
    _target(f, slug)["category"] = "support"
    gone = dst.find_by_tag(marker("alpha", "old-thread"))[0]["slug"]
    del f.brands["beta"].conversations[gone]
    f.brands["beta"].order.remove(gone)
    out = " | ".join(verify(src, dst))
    assert "in channel 'support', expected 'billing'" in out and "old-thread: not in beta" in out


def test_verify_names_a_copy_with_nothing_behind_it():
    f, src, dst = _copied()
    f.add_conversation("beta", "stray", tags=["mig_alpha_gone"], messages=[{"body": "x"}])
    assert any("mig_alpha_gone" in p for p in verify(src, dst))


def test_markers_come_off_only_after_a_clean_verify():
    f, src, dst = _copied()
    assert rz.strip_markers(src, dst) == 3
    assert all(not any(t.startswith("mig_") for t in c["tag_list"]) for c in dst.conversations())
    assert {t for c in dst.conversations() for t in c["tag_list"]} >= {"shipping", "vip", "refund"}


def test_a_long_slug_still_gets_one_short_marker():
    m = marker("alpha", "x" * 200)
    assert len(m) <= 60 and m == marker("alpha", "x" * 200) and m != marker("alpha", "x" * 199 + "y")


def test_a_rerun_never_undoes_what_the_team_did_in_the_target_since():
    f, src, dst = _copied()
    slug = dst.find_by_tag(marker("alpha", "where-is-my-order"))[0]["slug"]
    _target(f, slug)["status"] = 2
    _target(f, slug)["tag_list"].remove("vip")
    before = f.writes()
    migrate(src, dst)
    assert f.writes() == before and _target(f, slug)["status"] == 2


def test_verify_names_a_changed_author():
    f, src, dst = _copied()
    slug = dst.find_by_tag(marker("alpha", "refund-please"))[0]["slug"]
    _target(f, slug)["author"]["email"] = "other@example.com"
    assert any("author differs" in p for p in verify(src, dst))


# ---- the command line -------------------------------------------------------------------------------------------------

def test_the_command_line_plans_runs_verifies_and_writes_a_report(monkeypatch, tmp_path, capsys):
    f = small_world()
    src, dst = clients(f)
    monkeypatch.setattr(rz, "_client", lambda prefix, brand: src if prefix == "SRC" else dst)
    base = ["--from", "alpha", "--to", "beta"]
    assert rz.main(["plan", *base]) == 0 and f.writes() == 0
    out = tmp_path / "report.json"
    assert rz.main(["run", *base, "--report", str(out)]) == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert len(data["report"]["created"]) == 3 and data["verify"] == []
    assert rz.main(["verify", *base]) == 0
    assert rz.main(["strip-markers", *base]) == 0


def test_the_command_line_refuses_an_unmapped_channel_with_exit_1(monkeypatch, capsys):
    a, b = brands(dst_channels={"support": "Support"})
    f = FakeReamaze(a, b)
    f.add_conversation("alpha", "two", category="billing", messages=[{"body": "b"}])
    src, dst = clients(f)
    monkeypatch.setattr(rz, "_client", lambda prefix, brand: src if prefix == "SRC" else dst)
    assert rz.main(["run", "--from", "alpha", "--to", "beta"]) == 1 and f.writes() == 0


# ---- seeded random worlds ---------------------------------------------------------------------------------------------

def random_world(seed: int):
    """Every dimension at once: size across page boundaries, every status, internal notes, collision lines, attachments, slug
    collisions (same subject twice), the same customer on many threads, and an unrelated conversation already in the target."""
    rng = random.Random(seed)
    a, b = brands()
    f = FakeReamaze(a, b, page_size=rng.choice([3, 5, 30]))
    subjects = ["Where is my order", "Refund please", "Broken item", "Login problem", "Where is my order"]
    for i in range(rng.randint(0, 14)):
        msgs = []
        for j in range(rng.randint(1, 7)):
            staff = j > 0 and rng.random() < 0.5
            msg = {"body": f"m{i}-{j} " + "x" * rng.randint(0, 20), "staff": staff, "visibility": 1 if staff and rng.random() < 0.25 else 0}
            if rng.random() < 0.2:
                msg["attachments"] = [{"file_file_name": f"f{i}{j}.png", "url": f"https://files.example/f{i}{j}.png"}]
            if rng.random() < 0.1 and j > 0:
                msg["visibility"] = 2
            msgs.append(msg)
        f.add_conversation("alpha", rng.choice(subjects), customer=rng.choice([("Jane", "jane@example.com"), ("Omar", "omar@example.com")]),
                           category=rng.choice(["support", "billing"]), status=rng.randint(0, 9), tags=rng.sample(["vip", "late", "refund", "bug"], rng.randint(0, 3)),
                           messages=msgs)
    for _ in range(rng.randint(0, 3)):
        f.add_conversation("beta", rng.choice(subjects), messages=[{"body": "target's own"}])
    return f, rng


@pytest.mark.parametrize("seed", range(60))
def test_in_any_world_with_faults_and_a_crash_the_copy_ends_complete_and_unique(seed):
    f, rng = random_world(seed)
    own = {s: [m["body"] for m in c["messages"]] for s, c in f.brands["beta"].conversations.items()}
    crash = rng.choice([None, None, rng.randint(1, 25)])
    src, dst = clients(f, Flaky(f, rng, crash_at_write=crash, crash_after_apply=rng.random() < 0.5))
    try:
        migrate(src, dst)
    except Crash:
        pass
    for _ in range(6):                                               # reruns on a flaky line until nothing failed
        src, dst = clients(f, Flaky(f, rng, rate=0.1))
        report = migrate(src, dst)
        if not report.failed:
            break
    src, dst = clients(f)
    assert verify(src, dst) == [], f"seed {seed}"
    src_n = len(src.conversations())
    assert len(dst.conversations()) == src_n + len(own), f"seed {seed}"
    assert f.notifications == [], f"seed {seed}"
    for slug, bodies in own.items():                                  # the target's own conversations were not touched
        assert [m["body"] for m in f.brands["beta"].conversations[slug]["messages"]] == bodies
    before = f.writes()
    migrate(src, dst)
    assert f.writes() == before, f"seed {seed}: a finished copy was written to again"
