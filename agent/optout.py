"""Opt-out: a contact who texts STOP gets one plain confirmation and nothing after it, until they text START.

The keywords are the ones US carriers treat as an opt-out (STOP, STOPALL, UNSUBSCRIBE, CANCEL, END, QUIT, REVOKE, OPTOUT),
counted only when the word is the whole message, so "cancel order 1019" and "stop the shipment" stay ordinary messages. A
few plain sentences count too ("stop texting me", "take me off your list"). It is decided in code before any model reads
the message. The contact is the email when there is one, otherwise the conversation id (a WhatsApp sender, a web visitor).
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from pathlib import Path
from typing import Protocol

from .rules import straighten

STOP_REPLY = "You're opted out, so we won't send you any more messages. Reply START if you want to hear from us again."
START_REPLY = "You're opted back in, so we can message you again. What can we help with?"

STOP_MESSAGES = frozenset({"stop", "stopall", "stop all", "unsubscribe", "cancel", "end", "quit", "revoke", "optout", "opt out",
                           "stop please", "please stop", "stop it", "unsubscribe please", "please unsubscribe"})
START_MESSAGES = frozenset({"start", "unstop", "start please", "please start"})

_VERBS = r"(?:texting|messaging|contacting|emailing|calling)"
STOP_SENTENCES = re.compile(
    r"\bstop " + _VERBS + r" (?:me|us|this number|my (?:phone|number|email))\b"
    r"|^\W*(?:please )?stop " + _VERBS + r"(?: please)?\W*$"
    r"|\bstop sending (?:me |us )?(?:any(?: more)? |more |these |your )?(?:texts?|messages?|emails?|sms)\b"
    r"|\bunsubscribe me\b|\bopt me out\b|\bi (?:want|would like|need) to (?:opt out|unsubscribe)\b"
    r"|\b(?:remove|take) (?:me|my number) (?:from|off) (?:of )?(?:your|this|the) (?:(?:text|sms|mailing|contact|marketing) )?list\b"
    r"|\b(?:do not|don't|dont) (?:text|message|contact) (?:me|us|this number)(?: (?:again|anymore|any more|ever again))?"
    r"(?=\s*(?:$|[.!,;]|please\b))", re.I)
NEGATED = re.compile(r"\b(?:don't|dont|do not|never|won't|not to|not)\s+$", re.I)


def classify(message: str) -> str | None:
    """"stop", "start" or None."""
    text = straighten(message).lower()
    bare = re.sub(r"[\s_\-,.!]+", " ", re.sub(r"^[\W_]+|[\W_]+$", "", text))
    if bare in STOP_MESSAGES:
        return "stop"
    if bare in START_MESSAGES:
        return "start"
    for found in STOP_SENTENCES.finditer(text):
        if not NEGATED.search(text[:found.start()]):      # "please don't stop texting me" asks for the opposite
            return "stop"
    return None


def contact_key(email: str, conversation_id: str | None) -> str:
    return (email or conversation_id or "").strip().lower()


class OptOuts(Protocol):
    def opted_out(self, contact: str) -> bool: ...
    def opt_out(self, contact: str) -> None: ...
    def opt_in(self, contact: str) -> None: ...


class MemoryOptOuts:
    """One process, forgotten on restart: for tests and demos."""

    def __init__(self):
        self._out: set[str] = set()

    def opted_out(self, contact: str) -> bool:
        return contact in self._out

    def opt_out(self, contact: str) -> None:
        self._out.add(contact)

    def opt_in(self, contact: str) -> None:
        self._out.discard(contact)


class FileOptOuts:
    """An append-only JSON lines file, so a restart keeps every STOP. It holds a hash of the contact, never the address or
    number, and it is read on each check so two processes (the server and a lane run from cron) see the same record."""

    def __init__(self, path: Path):
        self._path = Path(path)
        self._lock = threading.Lock()

    @staticmethod
    def _digest(contact: str) -> str:
        return hashlib.sha256(contact.encode("utf-8")).hexdigest()

    def opted_out(self, contact: str) -> bool:
        if not self._path.exists():
            return False
        want, out = self._digest(contact), False
        for line in self._path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
                if row["contact"] == want:
                    out = row["state"] == "out"          # the last line for a contact wins
            except (ValueError, KeyError, TypeError):
                continue
        return out

    def opt_out(self, contact: str) -> None:
        self._append(contact, "out")

    def opt_in(self, contact: str) -> None:
        self._append(contact, "in")

    def _append(self, contact: str, state: str) -> None:
        row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "contact": self._digest(contact), "state": state}
        with self._lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with self._path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row) + "\n")
