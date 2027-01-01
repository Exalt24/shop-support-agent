"""Draft an answer on every open Gorgias ticket that is waiting on the shop, as an internal note a person checks and sends.

    python -m agent.gorgias_lane            draft the notes
    python -m agent.gorgias_lane --dry-run  print them and write nothing

Needs GORGIAS_DOMAIN (the name before .gorgias.com), GORGIAS_EMAIL and GORGIAS_API_KEY, plus what the agent itself needs.
Nothing is ever sent to a customer: the lane only calls note(). A note carries the id of the message it answers, so a second run
writes nothing until the customer writes again. Run it from a scheduler or a cron line.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any, Callable, Mapping

from .gorgias import GorgiasClient, GorgiasError

MARK = "Draft from the support agent for message %s"
MAX_QUESTION = 4000


def waiting_message(ticket: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The customer's latest message when nothing has answered it and it has no draft yet."""
    messages = sorted(ticket.get("messages") or [], key=lambda m: (m.get("created_datetime") or "", m.get("id") or 0))
    spoken = [m for m in messages if m.get("public", True) and m.get("channel") != "internal-note"]
    if not spoken or spoken[-1].get("from_agent"):
        return None
    last = spoken[-1]
    mark = MARK % last.get("id")
    drafted = any((m.get("body_text") or "").startswith(mark + "\n") for m in messages if not m.get("public", True))
    return None if drafted else last


def draft_note(message: Mapping[str, Any], result: Any) -> str:
    lines = [MARK % message.get("id")]
    if result.action == "suppressed":
        lines.append("Send nothing: this customer opted out of messages.")
        if result.escalation_reason:
            lines.append("Needs a person: %s." % result.escalation_reason)
    elif result.action == "escalated":
        lines.append("Needs a person: %s. Suggested holding reply:" % result.escalation_reason)
    lines.append(result.reply)
    return "\n".join(lines)


def run(client: GorgiasClient, agent: Any, author_email: str, *, limit: int = 30, dry_run: bool = False,
        out: Callable[[str], None] = print) -> dict:
    counts = {"open": 0, "drafted": 0, "failed": 0}
    for summary in client.tickets(limit=limit):
        if summary.get("status") != "open" or summary.get("spam"):
            continue
        counts["open"] += 1
        try:
            ticket = client.ticket(summary["id"])
            message = waiting_message(ticket)
            if message is None:
                continue
            email = (message.get("sender") or {}).get("email") or (ticket.get("customer") or {}).get("email") or ""
            text = (message.get("stripped_text") or message.get("body_text") or "").strip()[:MAX_QUESTION]
            if not email or not text:
                continue
            note = draft_note(message, agent.handle(text, email, "gorgias-%s" % summary["id"]))
            if not dry_run:
                client.note(summary["id"], note, author_email=author_email)
            counts["drafted"] += 1
            out("ticket %s: %s" % (summary["id"], note.replace("\n", " | ")))
        except GorgiasError as e:  # one bad ticket must not stop the rest
            counts["failed"] += 1
            out("ticket %s: %s" % (summary.get("id"), e))
    return counts


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Draft internal notes on waiting Gorgias tickets.")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=30)
    args = ap.parse_args(argv)
    env = os.environ if env is None else env
    missing = [n for n in ("GORGIAS_DOMAIN", "GORGIAS_EMAIL", "GORGIAS_API_KEY") if not env.get(n)]
    if missing:
        print("set %s" % ", ".join(missing), file=sys.stderr)
        return 2
    root = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(root))
    from serve import build_default_agent
    from .audit import AuditLog
    from .handoff import handoffs_from_env

    agent = build_default_agent(handoffs_from_env(env, AuditLog(root / "logs" / "audit.jsonl").write))
    client = GorgiasClient(env["GORGIAS_DOMAIN"], env["GORGIAS_EMAIL"], env["GORGIAS_API_KEY"])
    counts = run(client, agent, env["GORGIAS_EMAIL"], limit=args.limit, dry_run=args.dry_run)
    print("open %(open)d, drafted %(drafted)d, failed %(failed)d" % counts)
    return 1 if counts["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
