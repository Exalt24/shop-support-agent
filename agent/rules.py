"""Reply rules per kind of business, on top of the grounding guard.

The shop set is empty: the guard in guard.py is the whole rule. The insurance set names the subjects only a licensed
person may speak to: approval, cover, when cover starts, premiums and payouts. It is used on both sides of the model.
A customer message on one of those subjects goes to a person before any model reads it, and a drafted reply that
touches one is refused and goes to a person, with no second try.

The match is on the subject, not on how a promise is worded, because "you're guaranteed approval", "you qualify" and
"you'll be covered from today" are the same promise in different words. The cost is that a harmless sentence naming
one of these subjects also goes to a person, which is the cheaper mistake. Word rules cannot catch every wording, so a
new way of saying it belongs in the pattern, with the sentence as a test.
"""
from __future__ import annotations

import re
from dataclasses import dataclass


def straighten(text: str) -> str:
    """Typographic apostrophes become straight ones, since a model writes "you\u2019re" and the patterns say "you're"."""
    return text.replace("\u2019", "'").replace("\u2018", "'").replace("\u02bc", "'")


@dataclass(frozen=True)
class RuleSet:
    name: str
    subjects: tuple[tuple[str, re.Pattern], ...] = ()   # (subject, pattern): only a person speaks to these
    prompt: str = ""                                    # added to the answer prompt, so fewer drafts are refused
    store_lookups: bool = True                          # False: answers come from the approved text only
    policy_file: str = "policy.md"                      # the approved text serve.py loads for this kind of business

    def match(self, text: str) -> tuple[str, str] | None:
        """(subject, the words that matched), or None."""
        flat = straighten(text)
        for subject, pattern in self.subjects:
            found = pattern.search(flat)
            if found:
                return subject, found.group(0)
        return None


def _p(pattern: str) -> re.Pattern:
    return re.compile(pattern, re.I)


SHOP = RuleSet("shop")

INSURANCE = RuleSet(
    "insurance",
    subjects=(
        ("approval", _p(r"\b(?:(?:pre[- ]?)?approv\w*|guarant\w*|qualif(?:y|ies|ied|ying|ication)\w*|eligib\w*|underwrit\w*|"
                        r"accepted|acceptance|medical exam)\b")),
        ("cover", _p(r"\b(?:cover(?:ed|s|age|ing)?|insured|protected|in force)\b")),
        ("start of cover", _p(r"\b(?:in effect|takes? effect|kicks? in|effective (?:date|immediately|today|tomorrow|from|on|as of)|"
                              r"(?:policy|plan|protection) (?:\w+ ){0,2}?(?:starts?|begins?|is active|active))\b")),
        ("premium", _p(r"\b(?:premiums?|pric(?:e|es|ed|ing)|rates?|costs?|quot(?:e|es|ed)|monthly|per (?:month|year|week|day)|"
                       r"a (?:month|year)|how much)\b|[$\u00a3\u20ac\u20b1]\s?\d|\b\d[\d,.]*\s?(?:dollars?|usd|bucks)\b")),
        ("payout", _p(r"\b(?:pay(?:s|ing)? ?outs?|paid out|death benefit|benefits?|beneficiar\w+|claims?|lump sum|"
                      r"(?:we|it|the policy|your family)(?:'ll| will) (?:be )?(?:pay|paid|receive|get)s?)\b")),
    ),
    prompt=("\n- This is an insurance business. Do not mention approval, qualifying, cover, when cover starts, premiums, prices "
            "or payouts at all, not even to say who explains them. If the customer needs one of those, say only that a licensed "
            "agent will follow up."),
    store_lookups=False,
    policy_file="policy_insurance.md",
)

RULE_SETS = {r.name: r for r in (SHOP, INSURANCE)}


def rule_set(name: str | None) -> RuleSet:
    """The named set, the shop's when none is named. An unknown name stops the start, since a typo must not drop the rules."""
    key = (name or "").strip().lower() or SHOP.name
    if key not in RULE_SETS:
        raise ValueError("unknown rule set %r: use one of %s" % (name, ", ".join(sorted(RULE_SETS))))
    return RULE_SETS[key]
