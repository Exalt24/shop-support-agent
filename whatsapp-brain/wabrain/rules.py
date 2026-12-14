"""The plain rules behind "waiting on you" and "open task". They are word lists and regular expressions. They do not understand anything.

* A REQUEST is a message containing one of REQUEST_PHRASES as a whole word or phrase, or starting with `todo:`, `task:` or `action:`.
* A QUESTION is a message containing a question mark.
* A message ADDRESSES THE OWNER when it contains one of the owner's aliases as a whole word (case ignored) or an `@number` that is the
  start of one of the owner's WhatsApp ids.
* DONE is a message containing one of DONE_WORDS as a whole word, or a check mark.

docs/whatsapp-brain.md lists what each rule gets wrong.
"""
from __future__ import annotations

import re
from typing import Iterable

REQUEST_PHRASES = ("please", "pls", "plz", "kindly", "can you", "could you", "would you", "can someone", "need you to", "i need",
                   "we need", "need to", "todo", "to-do", "action item", "make sure", "don't forget", "dont forget", "remind",
                   "follow up", "deadline")
DONE_WORDS = ("done", "finished", "completed", "fixed", "sent", "resolved", "deployed", "delivered")

REQUEST_RE = re.compile(r"(?<!\w)(?:%s)(?!\w)" % "|".join(re.escape(p) for p in REQUEST_PHRASES), re.IGNORECASE)
TASK_MARKER_RE = re.compile(r"^\s*(?:todo|task|action)\s*:", re.IGNORECASE)
DONE_RE = re.compile(r"(?<!\w)(?:%s)(?!\w)|✅" % "|".join(DONE_WORDS), re.IGNORECASE)
MENTION_RE = re.compile(r"@(\d{5,})")


def is_question(body: str) -> bool:
    return "?" in body


def is_request(body: str) -> bool:
    return bool(REQUEST_RE.search(body) or TASK_MARKER_RE.search(body))


def is_done(body: str) -> bool:
    return bool(DONE_RE.search(body))


def numbers_of(ids: Iterable[str]) -> list[str]:
    return [i.split("@", 1)[0] for i in ids if i]


def mentions_in(body: str) -> list[str]:
    return MENTION_RE.findall(body)


def addresses(body: str, aliases: Iterable[str], owner_ids: Iterable[str]) -> bool:
    for alias in aliases:
        if alias and re.search(r"(?<!\w)%s(?!\w)" % re.escape(alias), body, re.IGNORECASE):
            return True
    owner_numbers = numbers_of(owner_ids)
    return any(n and num.startswith(n) or n.startswith(num) for num in mentions_in(body) for n in owner_numbers)
