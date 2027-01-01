"""Zendesk lane: a ticket webhook in, the support agent's answer back as a private draft or a public reply, under a daily spend cap.

Written against the pages saved in docs/vendor-contract/zendesk-*.txt. Never run against a live Zendesk account: the tests use the
stand-in in agent/zendesk_fake.py. Each rule names its source.

  Auth (zendesk-security-and-auth.txt): an OAuth access token goes in "Authorization: Bearer {token}"; an API token (marked
    deprecated there) is Basic auth with "{email_address}/token:{api_token}". Both are built here, the token never goes anywhere else.
  Show ticket (zendesk-tickets-show-and-update.txt): GET /api/v2/tickets/{id} returns the ticket without its comments; "include=users"
    side-loads the requester. List comments (zendesk-ticket-comments.txt): GET /api/v2/tickets/{id}/comments, ascending by default.
  Update ticket (same page): PUT /api/v2/tickets/{id} with {"ticket": {"comment": {"body", "public"}, "additional_tags": [...],
    "safe_update": true, "updated_stamp": <the ticket's updated_at>}}. "safe_update ... protects against ticket update collisions"
    and a collision answers 409. "The initial value set on ticket creation persists for any additional comment unless you change
    it" (comments page), so `public` is always sent.
  Rate limits (zendesk-rate-limits.txt): a 429 carries a Retry-After header, "waits the Retry-After interval before retrying".
  Webhook signature (zendesk-webhook-verifying-authenticity.txt): base64(HMACSHA256(TIMESTAMP + BODY)) with the webhook's signing
    secret, sent in X-Zendesk-Webhook-Signature and X-Zendesk-Webhook-Signature-Timestamp. The page says the signature "will also help
    prevent against replay attacks" and gives no age limit, so MAX_SIGNATURE_AGE is this lane's own rule, not Zendesk's.
  Duplicates (zendesk-webhooks-creating-and-monitoring.txt): "It is possible for a webhook to be invoked by the same action multiple
    times"; "To detect duplicate invocations for a single event, use webhook signatures"; "ensure actions resulting from your
    webhooks are idempotent". A retry on 409, and on 429 or 503 with a short Retry-After, comes from Zendesk, and a request that
    times out after 12 seconds is retried up to five times, so the answer to a webhook must be fast and a second delivery must do
    nothing: the ticket carries a tag per answered customer comment (ai_c<comment id>), written in the same update as the answer.

What the lane never does: decide anything the agent's own floor sends to a person, answer without a guard-checked reply, spend past
the daily cap (the model is not called once it would be exceeded), or post a public reply for an intent outside `auto_intents`.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from .llm import LLM, LLMError
from .zoho_crm import HttpxTransport, Transport, TransportError

MAX_RETRY_WAIT = 60.0
RETRY_STATUSES = (429, 503)
MAX_SIGNATURE_AGE = 300.0
TAG_DRAFT = "ai_draft"
TAG_ESCALATED = "ai_needs_human"
TAG_PAUSED = "ai_budget_paused"
TAG_OPTED_OUT = "ai_opted_out"
COMMENT_TAG = "ai_c"


def answered_tag(comment_id: Any) -> str:
    return f"{COMMENT_TAG}{comment_id}"


# ---- webhook signature ------------------------------------------------------------------------------------------------

def sign(secret: str, timestamp: str, body: bytes) -> str:
    """base64(HMACSHA256(TIMESTAMP + BODY)), the page's own formula."""
    return base64.b64encode(hmac.new(secret.encode("utf-8"), timestamp.encode("utf-8") + body, hashlib.sha256).digest()).decode("ascii")


def _age(timestamp: str, now: float) -> float | None:
    try:
        return now - datetime.fromisoformat(timestamp.replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()
    except (ValueError, AttributeError):
        return None


def signature_ok(secret: str, body: bytes, headers: Mapping[str, str], now: float | None = None) -> bool:
    h = {k.lower(): v for k, v in headers.items()}
    sig, ts = h.get("x-zendesk-webhook-signature"), h.get("x-zendesk-webhook-signature-timestamp")
    if not sig or not ts or not secret:
        return False
    age = _age(ts, time.time() if now is None else now)
    if age is None or age > MAX_SIGNATURE_AGE or age < -MAX_SIGNATURE_AGE:
        return False
    return hmac.compare_digest(sig.encode("utf-8"), sign(secret, ts, body).encode("ascii"))


# ---- spend cap --------------------------------------------------------------------------------------------------------

class BudgetExceeded(LLMError):
    """The next model call would take the day's spend past the cap, so it is not made."""


@dataclass
class SpendLedger:
    """Dollars spent on model calls per UTC day. An estimate: the LLM interface returns text, not usage, so tokens are
    characters divided by four (rounded up) priced at `usd_in` and `usd_out` per million tokens."""
    cap_usd: float
    usd_in: float = 0.15
    usd_out: float = 0.60
    clock: Callable[[], float] = time.time
    days: dict[str, float] = field(default_factory=dict)
    refusals: int = 0                                    # model calls refused because they would pass the cap

    def _day(self) -> str:
        return datetime.fromtimestamp(self.clock(), timezone.utc).strftime("%Y-%m-%d")

    def spent(self) -> float:
        return self.days.get(self._day(), 0.0)

    def cost(self, chars_in: int, chars_out: int) -> float:
        return math.ceil(chars_in / 4) * self.usd_in / 1e6 + math.ceil(chars_out / 4) * self.usd_out / 1e6

    def allows(self, worst_case_usd: float) -> bool:
        return self.spent() + worst_case_usd <= self.cap_usd

    def add(self, usd: float) -> None:
        self.days[self._day()] = self.spent() + usd


class MeteredLLM:
    """Wraps the agent's model. Before every call the worst case (the whole prompt plus `max_tokens` of answer) must fit under
    the cap, otherwise BudgetExceeded is raised and the agent's own rule for a model outage sends the turn to a person."""

    def __init__(self, inner: LLM, ledger: SpendLedger):
        self._inner, self.ledger = inner, ledger
        self.calls = 0

    def complete(self, system: str, user: str, *, max_tokens: int = 1800) -> str:
        chars_in = len(system) + len(user)
        if not self.ledger.allows(self.ledger.cost(chars_in, max_tokens * 4)):
            self.ledger.refusals += 1
            raise BudgetExceeded("the daily model spend cap would be exceeded")
        text = self._inner.complete(system, user, max_tokens=max_tokens)
        self.calls += 1
        self.ledger.add(self.ledger.cost(chars_in, len(text)))
        return text


# ---- the Zendesk client -----------------------------------------------------------------------------------------------

def auth_header(token: str, email: str | None = None) -> str:
    if email:
        return "Basic " + base64.b64encode(f"{email}/token:{token}".encode("utf-8")).decode("ascii")
    return "Bearer " + token


@dataclass
class PostResult:
    status: str                      # "posted", "duplicate", "conflict" or "refused"
    code: str | None = None


class ZendeskClient:
    def __init__(self, subdomain: str, token: str, email: str | None = None, http: Transport | None = None, *,
                 base: str | None = None, sleep: Callable[[float], None] = time.sleep, max_attempts: int = 4):
        self._base = (base or f"https://{subdomain}.zendesk.com").rstrip("/")
        self._auth = auth_header(token, email)
        self._http, self._sleep, self._max = http or HttpxTransport(), sleep, max_attempts

    def _headers(self) -> dict:
        return {"Authorization": self._auth, "Content-Type": "application/json", "Accept": "application/json"}

    @staticmethod
    def _retry_after(r) -> float:
        try:
            return max(0.0, float((getattr(r, "headers", None) or {}).get("Retry-After")))
        except (TypeError, ValueError):
            return 1.0

    def _call(self, method: str, path: str, body: Any = None, params: Mapping[str, str] | None = None,
              recheck: Callable[[], bool] | None = None):
        """One request with the documented retry rule. Returns (response or None, failure code or None).

        `recheck` runs before a retry of a write: a timeout or a 5xx does not say whether Zendesk applied it, so the ticket is
        read again and, when the answer is already on it, the write is not repeated (the response then is `None, "applied"`)."""
        wait = 0.5
        for attempt in range(1, self._max + 1):
            if attempt > 1 and recheck is not None and recheck():
                return None, "applied"
            try:
                r = self._http.request(method, f"{self._base}{path}", headers=self._headers(), params=params, body=body)
            except TransportError:
                r = None
            if r is not None and r.status_code in (200, 201):
                return r, None
            if r is not None and r.status_code in RETRY_STATUSES:
                if attempt < self._max:
                    self._sleep(min(self._retry_after(r), MAX_RETRY_WAIT))
                continue
            if r is not None and r.status_code < 600:
                return None, f"http_{r.status_code}"           # 401, 403, 404, 409, 422: a retry cannot fix it
            if attempt < self._max:
                self._sleep(wait)
                wait *= 2
        return None, "exhausted"

    def get_ticket(self, ticket_id: str | int):
        """(ticket, requester email, code). The requester is side-loaded with include=users."""
        r, code = self._call("GET", f"/api/v2/tickets/{ticket_id}", params={"include": "users"})
        if r is None:
            return None, None, code
        data = r.json()
        t = data["ticket"]
        email = next((u.get("email") for u in data.get("users", []) if u.get("id") == t.get("requester_id")), None)
        return t, email, None

    def comments(self, ticket_id: str | int):
        """Every comment, oldest first, following the cursor links (100 a page, per the comments page)."""
        out: list[dict] = []
        params: dict[str, str] | None = {"page[size]": "100"}
        path = f"/api/v2/tickets/{ticket_id}/comments"
        for _ in range(50):
            r, code = self._call("GET", path, params=params)
            if r is None:
                return None, code
            data = r.json()
            out.extend(data.get("comments", []))
            if not data.get("meta", {}).get("has_more"):
                return out, None
            params = {"page[size]": "100", "page[after]": data["meta"]["after_cursor"]}
        return out, "too_many_pages"

    def reply(self, ticket_id: str | int, body: str, *, public: bool, tags: list[str], updated_stamp: str, marker: str) -> PostResult:
        """Add a comment and tags in one update that is refused when the ticket changed since it was read (safe_update).
        `marker` is the tag that proves this very update landed: a lost answer is rechecked against it, never repeated."""
        def applied() -> bool:
            t, _, _ = self.get_ticket(ticket_id)
            return bool(t) and marker in (t.get("tags") or [])
        payload = {"ticket": {"comment": {"body": body, "public": public}, "additional_tags": tags,
                              "safe_update": True, "updated_stamp": updated_stamp}}
        r, code = self._call("PUT", f"/api/v2/tickets/{ticket_id}", payload, recheck=applied)
        if r is not None:
            return PostResult("posted")
        if code == "applied":
            return PostResult("duplicate")
        return PostResult("conflict" if code == "http_409" else "refused", code)


# ---- the lane ---------------------------------------------------------------------------------------------------------

@dataclass
class LaneConfig:
    mode: str = "draft"                                   # "draft": every answer is a private note; "auto": see auto_intents
    auto_intents: frozenset = frozenset({"order_status", "product_question"})
    max_conflict_retries: int = 2


@dataclass
class LaneResult:
    status: str                      # drafted, replied, escalated, paused, suppressed, skipped, refused, bad_signature, duplicate
    ticket_id: str | None = None
    detail: str = ""


class ZendeskLane:
    def __init__(self, agent, client: ZendeskClient, secret: str, ledger: SpendLedger, config: LaneConfig | None = None, *,
                 audit=None, clock: Callable[[], float] = time.time):
        self._agent, self._client, self._secret, self._ledger = agent, client, secret, ledger
        self._cfg, self._audit, self._clock = config or LaneConfig(), audit, clock
        self._seen: OrderedDict[str, None] = OrderedDict()

    def handle_webhook(self, body: bytes, headers: Mapping[str, str]) -> LaneResult:
        if not signature_ok(self._secret, body, headers, self._clock()):
            return LaneResult("bad_signature")
        sig = {k.lower(): v for k, v in headers.items()}["x-zendesk-webhook-signature"]
        if sig in self._seen:
            return LaneResult("duplicate", detail="same signature as a delivery already handled")
        try:
            ticket_id = str(json.loads(body)["ticket_id"])
        except (ValueError, KeyError, TypeError):
            return LaneResult("refused", detail="no ticket_id in the body")
        res = self.handle_ticket(ticket_id)
        if res.status != "refused":
            self._seen[sig] = None
            while len(self._seen) > 1000:
                self._seen.popitem(last=False)
        return res

    def handle_ticket(self, ticket_id: str) -> LaneResult:
        for _ in range(self._cfg.max_conflict_retries + 1):
            res = self._once(ticket_id)
            if res.status != "conflict":
                self._log(res)
                return res
        res = LaneResult("refused", ticket_id, "the ticket kept changing under the update")
        self._log(res)
        return res

    # -- internals ----------------------------------------------------------------------------------------------------

    def _once(self, ticket_id: str) -> LaneResult:
        ticket, email, code = self._client.get_ticket(ticket_id)
        if ticket is None:
            return LaneResult("refused", ticket_id, f"ticket read failed: {code}")
        if ticket.get("status") in ("solved", "closed"):
            return LaneResult("skipped", ticket_id, "ticket is solved or closed")
        comments, code = self._client.comments(ticket_id)
        if not comments:
            return LaneResult("refused", ticket_id, f"comments read failed: {code}")
        last = comments[-1]
        if last.get("author_id") != ticket.get("requester_id") or not last.get("public", True):
            return LaneResult("skipped", ticket_id, "the last comment is not a public one from the customer")
        marker = answered_tag(last["id"])
        if marker in (ticket.get("tags") or []):
            return LaneResult("skipped", ticket_id, "this customer comment was already answered")
        if not email:
            return LaneResult("refused", ticket_id, "no requester email on the ticket")
        message = (last.get("plain_body") or last.get("body") or "").strip()
        refused_before = self._ledger.refusals
        res = self._agent.handle(message, email, conversation_id=f"zd-{ticket_id}")
        if res.action == "suppressed":  # opted out: a private note, so a person knows why nothing went out
            status, public, tag = "suppressed", False, TAG_OPTED_OUT
            text = "Nothing was sent: this contact opted out of messages." + (
                f" A person should look: {res.escalation_reason}." if res.escalation_reason else "")
        elif res.action == "escalated":
            reason = res.escalation_reason or "needs a person"
            paused = self._ledger.refusals > refused_before      # the cap, not an outage, stopped the model
            status, public, tag = ("paused", False, TAG_PAUSED) if paused else ("escalated", False, TAG_ESCALATED)
            text = ("AI paused: today's model spend cap is reached, a person needs to answer this one." if paused
                    else f"AI escalated this to a person: {reason}.")
            if res.intent == "opt_out":
                text += " This contact asked us to stop messaging them."
        elif self._cfg.mode == "auto" and res.intent in self._cfg.auto_intents and not res.guard_violations:
            status, public, tag, text = "replied", True, None, res.reply
        else:
            status, public, tag, text = "drafted", False, TAG_DRAFT, "Draft reply for a person to check and send:\n\n" + res.reply
        tags = [marker] + ([tag] if tag else [])
        post = self._client.reply(ticket_id, text, public=public, tags=tags, updated_stamp=ticket["updated_at"], marker=marker)
        if post.status == "conflict":
            return LaneResult("conflict", ticket_id)
        if post.status == "refused":
            return LaneResult("refused", ticket_id, f"update refused: {post.code}")
        return LaneResult(status if post.status == "posted" else "duplicate", ticket_id, res.intent)

    def _log(self, res: LaneResult) -> None:
        if self._audit:
            self._audit.write({"lane": "zendesk", "ticket": res.ticket_id, "status": res.status, "detail": res.detail,
                               "spent_today_usd": round(self._ledger.spent(), 6), "cap_usd": self._ledger.cap_usd})
