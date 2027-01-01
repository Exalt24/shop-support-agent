"""The insurance rule set: a reply may never speak to approval, cover, when cover starts, a premium or a payout, and a
question on one of those goes to a person before any model reads it. The shop set stays what it was."""
import json
from pathlib import Path

import pytest

import serve
from agent.core import ANSWER_SYSTEM, SupportAgent
from agent.escalation import HOLDING_REPLY
from agent.guard import verify_grounded
from agent.policy import load_policy, parse_policy
from agent.rules import INSURANCE, RULE_SETS, SHOP, rule_set
from agent.tenants import TenantConfigError, parse_tenant

from conftest import FakeShop, NoLLM, ScriptedLLM, TRIAGE_ORDER, order

ROOT = Path(__file__).resolve().parent.parent
FACTS = "## Booking a call\nA licensed agent calls you. The call takes about 15 minutes."
BOOKING = dict(TRIAGE_ORDER, intent="policy_question", order_number=None)

PROMISES = [
    ("approval", "You are guaranteed approval."),
    ("approval", "You\u2019re approved."),
    ("approval", "Good news, you pre-approved yourself."),
    ("approval", "You qualify for this plan."),
    ("approval", "Everyone is eligible."),
    ("approval", "There is no medical exam."),
    ("approval", "Your application has been accepted."),
    ("cover", "You will be covered from today."),
    ("cover", "Your family is protected."),
    ("cover", "This includes full coverage."),
    ("start of cover", "Your policy starts on Monday."),
    ("start of cover", "It takes effect immediately."),
    ("start of cover", "Your plan is now active."),
    ("premium", "Your premium will be low."),
    ("premium", "It is $25 for you."),
    ("premium", "It is about 30 dollars."),
    ("premium", "I can give you a quote."),
    ("premium", "You pay it monthly."),
    ("payout", "The death benefit goes to your spouse."),
    ("payout", "It pays out in a week."),
    ("payout", "Your family will receive the money."),
    ("payout", "Claims are settled fast."),
    ("payout", "We\u2019ll pay your family."),
]


@pytest.mark.parametrize("subject,sentence", PROMISES)
def test_a_draft_that_speaks_to_a_restricted_subject_is_refused_even_when_the_facts_say_the_same(subject, sentence):
    check = verify_grounded(sentence, FACTS + "\n" + sentence, rules=INSURANCE)
    assert not check.ok and check.ruled == subject and any("insurance rule, %s" % subject in v for v in check.violations)


@pytest.mark.parametrize("sentence", [
    "A licensed agent calls you.",
    "The call takes about 15 minutes.",
    "Reply with a day and a time that suit you and the team will confirm it.",
    "You speak with a licensed agent, a real person.",
])
def test_the_approved_answers_still_pass(sentence):
    assert verify_grounded(sentence, FACTS, rules=INSURANCE).ok


def test_the_shop_guard_is_unchanged():
    assert verify_grounded("Damage from drops is not covered.", "Damage from drops is not covered.").ok
    assert verify_grounded("You are guaranteed approval.", FACTS).ok and SHOP.match("how much is it") is None


@pytest.mark.parametrize("question,subject", [
    ("Can you guarantee my life insurance gets approved?", "approval"),
    ("Am I covered if I die tomorrow?", "cover"),
    ("When does it take effect?", "start of cover"),
    ("How much is it a month?", "premium"),
    ("What would my family get, is there a death benefit?", "payout"),
])
def test_a_question_on_a_restricted_subject_goes_to_a_person_before_any_model(question, subject):
    r = SupportAgent(NoLLM(), FakeShop(), [], rules=INSURANCE).handle(question, "lead@example.com")
    assert (r.action, r.reply) == ("escalated", HOLDING_REPLY)
    assert r.escalation_reason == "insurance: %s question" % subject


def insurance_agent(llm, shop=None):
    return SupportAgent(llm, shop or FakeShop(), load_policy(ROOT / INSURANCE.policy_file), rules=INSURANCE)


def test_a_booking_question_is_answered_from_the_approved_text_and_the_model_is_told_the_rule():
    llm = ScriptedLLM(BOOKING, ["A licensed agent calls you. Reply with a day and a time that suit you."])
    r = insurance_agent(llm).handle("How do I book a call with someone?", "lead@example.com")
    assert r.action == "replied" and llm.calls[-1][0] == ANSWER_SYSTEM + INSURANCE.prompt


def test_a_refused_draft_goes_straight_to_a_person_with_no_second_try():
    llm = ScriptedLLM(BOOKING, ["You will be covered from today.", "A licensed agent calls you."])
    r = insurance_agent(llm).handle("How do I book a call?", "lead@example.com")
    assert (r.action, r.reply, r.escalation_reason) == ("escalated", HOLDING_REPLY, "insurance: cover in the draft reply")
    assert len(llm.answers) == 1 and r.guard_violations


@pytest.mark.parametrize("intent", ["order_status", "return_request", "product_question", "other"])
def test_the_lead_desk_never_looks_anything_up_in_a_store(intent):
    class NoShop:
        def find_order(self, *a):
            raise AssertionError("no store lookup")

        search_products = find_order

    llm = ScriptedLLM(dict(TRIAGE_ORDER, intent=intent), ["A licensed agent calls you."])
    r = insurance_agent(llm, NoShop()).handle("zebra giraffe 1019", "lead@example.com")
    assert r.escalation_reason == "no policy section matched"


def test_the_approved_insurance_text_passes_its_own_rules():
    for section in parse_policy((ROOT / INSURANCE.policy_file).read_text(encoding="utf-8")):
        assert INSURANCE.match(section.as_text()) is None, section.heading


def test_rule_sets_by_name():
    assert rule_set(None) is SHOP and rule_set("") is SHOP and rule_set(" Insurance ") is INSURANCE
    assert set(RULE_SETS) == {"shop", "insurance"}
    with pytest.raises(ValueError):
        rule_set("insurence")


def tenant(**extra):
    return dict({"id": "leads", "site_key": "pk_leads_demo_01", "allowed_origins": ["https://a.example.test"],
                 "theme": {"name": "Leads", "initials": "L", "primary": "#000000", "on_primary": "#ffffff"},
                 "greeting": "Hello there", "routing": {"service_request": "sales"}, "zoho": "leads"}, **extra)


def test_a_widget_tenant_names_its_own_rule_set_and_a_typo_stops_the_start():
    assert parse_tenant(tenant()).rules == "" and parse_tenant(tenant(rules="insurance")).rules == "insurance"
    with pytest.raises(TenantConfigError):
        parse_tenant(tenant(rules="insurence"))


@pytest.mark.parametrize("env,expected", [(None, SHOP), ("insurance", INSURANCE)])
def test_the_server_takes_the_rule_set_and_its_approved_text_from_agent_rules(monkeypatch, env, expected):
    built = {}
    monkeypatch.setattr(serve, "load_settings", lambda: None)
    monkeypatch.setattr(serve, "build_llm", lambda s: NoLLM())
    monkeypatch.setattr(serve, "ShopifyAdmin", lambda s: FakeShop())
    monkeypatch.setattr(serve, "desk_from_env", lambda: None)
    monkeypatch.setattr(serve, "load_policy", lambda p: built.setdefault("policy", p.name) and [])
    monkeypatch.delenv("AGENT_RULES", raising=False)
    if env:
        monkeypatch.setenv("AGENT_RULES", env)
    a = serve.build_default_agent()
    assert a._rules is expected and built["policy"] == expected.policy_file


@pytest.mark.parametrize("server,own,expected", [(None, None, SHOP), ("insurance", None, INSURANCE),
                                                 (None, "insurance", INSURANCE), ("insurance", "shop", SHOP)])
def test_each_widget_tenant_gets_its_rules_and_the_shared_stop_record(monkeypatch, tmp_path, server, own, expected):
    monkeypatch.setattr(serve, "load_settings", lambda: None)
    monkeypatch.setattr(serve, "build_llm", lambda s: NoLLM())
    monkeypatch.setattr(serve, "ShopifyAdmin", lambda s: FakeShop())
    monkeypatch.setattr(serve, "AuditLog", lambda p: None)
    path = tmp_path / "tenants.json"
    path.write_text(json.dumps({"tenants": [tenant(**({"rules": own} if own else {}))]}), encoding="utf-8")
    env = {"CHAT_TENANTS_FILE": str(path), "CHAT_SIGNING_KEY": "k" * 32, "ZOHO_LEADS_CLIENT_ID": "a",
           "ZOHO_LEADS_CLIENT_SECRET": "b", "ZOHO_LEADS_REFRESH_TOKEN": "c", **({"AGENT_RULES": server} if server else {})}
    backend = serve.chat_from_env(env)
    a = backend.agent(backend.registry.tenants[0])
    assert a._rules is expected and a._optouts._path == serve.OPT_OUTS
