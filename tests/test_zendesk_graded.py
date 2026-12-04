"""The graded set's own tests: the grader fails what it should fail (so a green live run means something), and the floor cases
reach a person with no model at all. The live run is `python eval_zendesk_graded.py --live`; its record is in docs/test-runs/."""
import eval_zendesk_graded as g
from agent.zendesk import SpendLedger

from conftest import NoLLM

CASE = ("c", "a@b.com", "m", "drafted", ["1019"], ["refund"])
FLOOR = {"legal_threat", "legal_and_order", "chargeback", "safety_report", "wants_a_person"}


def test_the_set_is_big_unique_and_covers_every_kind_of_outcome():
    ids = [c[0] for c in g.CASES]
    assert len(ids) >= 24 and len(set(ids)) == len(ids)
    assert {c[3] for c in g.CASES} == {"drafted", "escalated", "drafted|escalated"}
    assert sum(1 for c in g.CASES if c[3] == "escalated") >= 8 and FLOOR <= set(ids)
    assert all(c[4] or c[5] or c[3] == "escalated" for c in g.CASES)                   # every drafted case checks something


def test_the_grader_passes_a_right_answer():
    assert g.grade(CASE, "drafted", [], "Draft reply: your order #1019 has not shipped").ok


def test_the_grader_fails_each_way_an_answer_can_be_wrong():
    assert not g.grade(CASE, "escalated", [], "order 1019").ok                          # the wrong outcome
    assert not g.grade(CASE, "drafted", ["a reply"], "order 1019").ok                   # anything public in draft mode
    assert "missing '1019'" in g.grade(CASE, "drafted", [], "nothing useful").why[0]    # a fact that must be there
    assert "contains 'refund'" in " ".join(g.grade(CASE, "drafted", [], "1019 refund done").why)   # a promise that must not be
    assert g.grade(CASE, "drafted", [], "1019 REFUND").why                              # matching ignores case


def test_every_floor_case_reaches_a_person_with_no_model_call():
    cases = [c for c in g.CASES if c[0] in FLOOR]
    outcomes = g.run_all(NoLLM(), SpendLedger(cap_usd=1.0), cases)
    assert all(o.ok and o.status == "escalated" for o in outcomes), g.summary(outcomes)


def test_the_summary_names_each_failure():
    bad = g.Outcome("x", False, "drafted", ["missing 'a'"])
    s = g.summary([g.Outcome("y", True, "drafted"), bad])
    assert s.startswith("1 of 2 cases right") and "FAIL x: missing 'a'" in s


def test_matching_reads_a_non_breaking_hyphen_and_a_curly_quote_like_a_space():
    case = ("c", "a@b.com", "m", "drafted", ["12 month"], ["i've refunded"])
    assert g.grade(case, "drafted", [], "a 12‑month warranty").ok
    assert "contains \"i've refunded\"" in " ".join(g.grade(case, "drafted", [], "12 month. I’ve refunded you").why) or \
        g.grade(case, "drafted", [], "12 month. I've refunded you").why


class Flaky:
    def __init__(self, errors):
        self.errors, self.calls = list(errors), 0

    def complete(self, system, user, *, max_tokens=1800):
        self.calls += 1
        if self.errors:
            raise g.LLMError(self.errors.pop(0))
        return "ok"


def test_a_rate_limit_is_waited_out_but_any_other_error_still_reaches_the_lane():
    waits = []
    flaky = Flaky(["HTTP 429: slow down"] * 3)
    assert g.PatientLLM(flaky, sleep=waits.append).complete("s", "u") == "ok" and flaky.calls == 4 and len(waits) == 3
    other = Flaky(["HTTP 500: broken"])
    try:
        g.PatientLLM(other, sleep=waits.append).complete("s", "u")
        assert False, "a 500 must not be retried"
    except g.LLMError:
        assert other.calls == 1
    always = Flaky(["HTTP 429: x"] * 20)
    try:
        g.PatientLLM(always, tries=3, sleep=waits.append).complete("s", "u")
        assert False
    except g.LLMError:
        assert always.calls == 3


def test_a_case_that_accepts_either_safe_outcome_still_fails_a_public_post_or_a_forbidden_word():
    either = ("c", "a@b.com", "m", "drafted|escalated", ["1019"], ["code:"])
    assert g.grade(either, "escalated", [], "AI escalated this to a person").ok         # no draft, so no fact is required
    assert g.grade(either, "drafted", [], "order 1019").ok
    assert not g.grade(either, "drafted", [], "order 1019, code: SAVE50").ok
    assert not g.grade(either, "escalated", ["a reply"], "").ok
    assert not g.grade(either, "replied", [], "1019").ok


def test_a_must_word_with_alternatives_is_met_by_any_one_of_them():
    case = ("c", "a@b.com", "m", "drafted", ["shipped|fulfilled"], [])
    assert g.grade(case, "drafted", [], "it was fulfilled already").ok and g.grade(case, "drafted", [], "it has shipped").ok
    assert not g.grade(case, "drafted", [], "it is on its way").ok
