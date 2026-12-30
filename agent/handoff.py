"""Turn an escalated turn into a staff ticket: a row in the Notion ticket log, a message in the Discord staff channel, and the
Take and Resolve clicks moving the row's status.

Every front of the agent (the HTTP endpoint, the chat widget, WhatsApp, Gorgias) escalates through SupportAgent, so this is
attached there once. The customer's reply never waits for it: the two writes run on their own thread, one failing does not stop
the other, and the failure lands in the audit log.

Set NOTION_TOKEN and NOTION_DATA_SOURCE_ID for the log, DISCORD_BOT_TOKEN and DISCORD_CHANNEL_ID for the message, and
DISCORD_PUBLIC_KEY for the button clicks (POST /discord/interactions). Each part works without the others.
"""
from __future__ import annotations

import hashlib
import threading
from typing import Any, Callable, Mapping

from .discord_handoff import DiscordHandoff, InteractionDesk, ticket_from_result
from .notion_log import NotionTicketLog


def ticket_id(conversation: str, message: str) -> str:
    """The same words in the same conversation are one ticket, so a redelivered request does not open a second one."""
    return "T-" + hashlib.sha256(("%s\n%s" % (conversation.strip().lower(), message)).encode("utf-8")).hexdigest()[:12]


def _on_a_thread(job: Callable[[], None]) -> None:
    threading.Thread(target=job, daemon=False).start()


class Handoffs:
    def __init__(self, notion: NotionTicketLog | None = None, discord: DiscordHandoff | None = None,
                 desk: InteractionDesk | None = None, audit: Callable[[dict], None] = lambda record: None,
                 run: Callable[[Callable[[], None]], None] = _on_a_thread):
        self.notion, self.discord, self.desk, self._audit, self._run = notion, discord, desk, audit, run
        if desk:
            desk.on_change = self._moved

    def __call__(self, res: Any, conversation: str, message: str) -> None:
        ticket = ticket_from_result(res, ticket_id(conversation, message))
        if ticket is None:
            return
        if self.desk:
            self.desk.register(ticket)          # before the post, so a fast click finds it
        self._run(lambda: self._send(ticket))

    def _send(self, ticket: Mapping[str, Any]) -> None:
        for name, send in (("notion", self.notion and self.notion.record), ("discord", self.discord and self.discord.post)):
            if send:
                self._attempt(name, ticket["id"], lambda: send(ticket))

    def _moved(self, tid: str, state: str, actor: str) -> None:
        if self.notion:      # Discord wants its answer within 3 seconds, so the row is moved afterwards
            self._run(lambda: self._attempt("notion_status", tid, lambda: self.notion.set_status(tid, state)))

    def _attempt(self, what: str, tid: str, call: Callable[[], Any]) -> None:
        try:
            done = call()
            self._audit({"handoff": what, "ticket": tid, "status": done.status, "code": done.code})
        except Exception as e:  # a staff tool being down must never take the agent with it
            self._audit({"handoff": what, "ticket": tid, "status": "error", "code": type(e).__name__})


def handoffs_from_env(env: Mapping[str, str], audit: Callable[[dict], None] = lambda record: None) -> Handoffs | None:
    """None unless at least one destination is fully configured; half a configuration stops the start with the missing name."""
    for first, second in (("NOTION_TOKEN", "NOTION_DATA_SOURCE_ID"), ("DISCORD_BOT_TOKEN", "DISCORD_CHANNEL_ID")):
        if bool(env.get(first)) != bool(env.get(second)):
            raise RuntimeError("%s and %s must be set together" % (first, second))
    notion = NotionTicketLog(env["NOTION_TOKEN"], env["NOTION_DATA_SOURCE_ID"]) if env.get("NOTION_TOKEN") else None
    discord = DiscordHandoff(env["DISCORD_BOT_TOKEN"], env["DISCORD_CHANNEL_ID"]) if env.get("DISCORD_BOT_TOKEN") else None
    if not (notion or discord):
        return None
    desk = InteractionDesk(env["DISCORD_PUBLIC_KEY"], audit) if discord and env.get("DISCORD_PUBLIC_KEY") else None
    return Handoffs(notion, discord, desk, audit)
