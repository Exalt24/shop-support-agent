"""A FAKE Re:amaze API, in process, for the tests. No network, no token, no account, no Re:amaze anywhere.

It follows the shapes on the pages saved in docs/vendor-contract/reamaze-*.txt: requests are scoped by the brand in the host
(https://{brand}.reamaze.io/api/v1/...), HTTP Basic auth with the staff login email and API token, GET /conversations that hides
archived conversations unless filter=all and pages with page, page_size, page_count and total_count, GET /conversations/{slug}/messages
newest first, POST /conversations (category is a channel slug of THAT brand, a bad body answers 422), POST /conversations/{slug}/messages
with origin_id, visibility, suppress_notifications and suppress_autoresolve, PUT /conversations/{slug} with status and tag_list,
GET /channels with the brand each channel belongs to. It is NOT Re:amaze: it knows no rate limit number, no automations, no email
delivery and no attachment handling, and the day a live account answers differently, this file was wrong.

Two choices make it a hard test rather than a friendly one. origin_id is stored and returned but NOT used to refuse a repeat, because the
page says it "will help prevent duplicates" and does not say it refuses them, so the migration has to be safe to repeat on its own. And a
staff message without suppress_autoresolve marks the conversation Done, as the page describes, so a migration that forgets the flag
shows up as changed statuses.

Faults are scripted: `script(status, body, headers)` makes the next call answer that way, `drop()` fails the next call in transport,
`lose_response()` lets the next write be applied and then loses the answer (the case a recheck exists for).
"""
from __future__ import annotations

import base64
import re
from typing import Any
from urllib.parse import urlparse

from .reamaze import PAGE_SIZE
from .zendesk_fake import HeaderResponse
from .zoho_crm import TransportError

ARCHIVED = 4


class FakeBrand:
    """One brand: its channels, its staff and its conversations. Several brands can live in one account (the intro page)."""

    def __init__(self, name: str, *, email: str = "ops@example.com", token: str = "tok", channels: dict[str, str] | None = None):
        self.name, self.email, self.token = name, email, token
        self.channels = dict(channels if channels is not None else {"support": "Support"})     # slug -> display name
        self.staff = {email}
        self.conversations: dict[str, dict] = {}
        self.order: list[str] = []


class FakeReamaze:
    """Implements the Transport protocol for any number of brands. `calls` is every request, as (method, url, body)."""

    def __init__(self, *brands: FakeBrand, page_size: int = PAGE_SIZE):
        self.brands = {b.name: b for b in brands}
        self.calls: list[tuple[str, str, Any]] = []
        self.notifications: list[tuple[str, str]] = []      # (brand, slug) of every write that would have emailed someone
        self._scripted: list[tuple[int, Any, dict]] = []
        self._drop = 0
        self._lose = 0
        self._clock = 0
        self._page = page_size

    # -- setting the world up -----------------------------------------------------------------------------------------

    def _stamp(self) -> str:
        self._clock += 1
        return f"2026-03-{1 + self._clock // 86400:02d}T{(self._clock // 3600) % 24:02d}:{(self._clock // 60) % 60:02d}:{self._clock % 60:02d}Z"

    def add_conversation(self, brand: str, subject: str, *, customer: tuple[str, str] = ("Jane", "jane@example.com"), category: str = "support",
                         status: int = 0, tags: list[str] | None = None, messages: list[dict] | None = None) -> str:
        """Seeds a conversation. Each message is {"body", "staff": bool, "visibility": 0|1, "name", "email"}; the first is the customer's."""
        b = self.brands[brand]
        slug = self._slug(b, subject)
        conv = {"subject": subject, "slug": slug, "status": status, "created_at": self._stamp(), "tag_list": list(tags or []),
                "author": {"name": customer[0], "email": customer[1]}, "category": category, "messages": [], "assignee": None}
        b.conversations[slug] = conv
        b.order.append(slug)
        for m in messages or [{"body": "Hello, I need help."}]:
            who = ({"name": m.get("name", "Agent"), "email": m.get("email", b.email)} if m.get("staff") else
                   {"name": m.get("name", customer[0]), "email": m.get("email", customer[1])})
            conv["messages"].append({"body": m["body"], "visibility": m.get("visibility", 0), "origin": 1, "origin_id": m.get("origin_id"),
                                     "created_at": self._stamp(), "user": who, "attachments": list(m.get("attachments") or [])})
        return slug

    def _slug(self, b: FakeBrand, subject: str) -> str:
        base = re.sub(r"[^a-z0-9]+", "-", subject.lower()).strip("-") or "conversation"
        slug, n = base, 1
        while slug in b.conversations:
            n += 1
            slug = f"{base}-{n}"
        return slug

    # -- faults ---------------------------------------------------------------------------------------------------------

    def script(self, status: int, body: Any = None, headers: dict | None = None) -> None:
        self._scripted.append((status, body, headers or {}))

    def drop(self, times: int = 1) -> None:
        self._drop += times

    def lose_response(self, times: int = 1) -> None:
        self._lose += times

    # -- reading the result ---------------------------------------------------------------------------------------------

    def writes(self) -> int:
        return sum(1 for m, _, _ in self.calls if m in ("POST", "PUT"))

    def bodies(self, brand: str, slug: str, *, visibility: int | None = None) -> list[str]:
        return [m["body"] for m in self.brands[brand].conversations[slug]["messages"] if visibility is None or m["visibility"] == visibility]

    # -- the wire ---------------------------------------------------------------------------------------------------------

    def request(self, method, url, *, headers, params=None, body=None):
        self.calls.append((method, url, body))
        if self._drop:
            self._drop -= 1
            raise TransportError("ConnectionReset")
        if self._scripted:
            status, payload, hdrs = self._scripted.pop(0)
            return HeaderResponse(status, payload, hdrs)
        u = urlparse(url)
        host = (u.hostname or "")
        brand = self.brands.get(host.split(".reamaze.io")[0]) if host.endswith(".reamaze.io") else None
        if brand is None:
            return HeaderResponse(404, {"error": "unknown brand host"})
        want = "Basic " + base64.b64encode(f"{brand.email}:{brand.token}".encode()).decode()
        if headers.get("Authorization") != want:
            return HeaderResponse(401, {"error": "unauthorized"})
        if "json" not in (headers.get("Accept") or "") and not u.path.endswith(".json"):
            return HeaderResponse(406, {"error": "send Accept: application/json"})
        parts = u.path.strip("/").split("/")                 # api v1 conversations <slug> [messages]
        if parts[:2] != ["api", "v1"] or len(parts) < 3:
            return HeaderResponse(404, {"error": "not found"})
        res = self._route(brand, method, parts[2:], params or {}, body)
        if self._lose and method in ("POST", "PUT"):
            self._lose -= 1
            raise TransportError("ReadTimeout")                 # applied, answer lost
        return res

    def _route(self, b: FakeBrand, method: str, parts: list[str], params: dict, body: Any):
        if parts == ["channels"] and method == "GET":
            chans = [{"name": n, "slug": s, "channel": 1, "brand": {"name": b.name.title(), "url": b.name}} for s, n in b.channels.items()]
            return HeaderResponse(200, {"total_count": len(chans), "channels": chans})
        if parts == ["conversations"] and method == "GET":
            return self._list_conversations(b, params)
        if parts == ["conversations"] and method == "POST":
            return self._create(b, (body or {}).get("conversation"))
        if len(parts) >= 2 and parts[0] == "conversations":
            conv = b.conversations.get(parts[1])
            if conv is None:
                return HeaderResponse(404, {"error": "no such conversation"})
            if len(parts) == 2 and method == "GET":
                return HeaderResponse(200, self._conv_json(b, conv))
            if len(parts) == 2 and method == "PUT":
                return self._update(b, conv, (body or {}).get("conversation") or {})
            if parts[2:] == ["messages"] and method == "GET":
                return self._list_messages(b, conv, params)
            if parts[2:] == ["messages"] and method == "POST":
                return self._add_message(b, conv, (body or {}).get("message"))
        return HeaderResponse(404, {"error": "not found"})

    def _conv_json(self, b: FakeBrand, c: dict) -> dict:
        first = c["messages"][0]["body"] if c["messages"] else ""
        return {"subject": c["subject"], "slug": c["slug"], "status": c["status"], "created_at": c["created_at"], "tag_list": list(c["tag_list"]),
                "message": {"body": first}, "author": dict(c["author"]), "assignee": c["assignee"],
                "category": {"name": b.channels.get(c["category"], c["category"]), "slug": c["category"], "channel": 1}}

    def _paged(self, items: list, params: dict, key: str):
        size = self._page
        count = max(1, -(-len(items) // size))
        try:
            page = max(1, int(params.get("page", 1)))
        except (TypeError, ValueError):
            page = 1
        chunk = items[(page - 1) * size: page * size]
        return HeaderResponse(200, {"page_size": size, "page_count": count, "total_count": len(items), key: chunk})

    def _list_conversations(self, b: FakeBrand, params: dict):
        flt = params.get("filter", "")
        convs = [b.conversations[s] for s in b.order]
        if flt == "archived":
            convs = [c for c in convs if c["status"] == ARCHIVED]
        elif flt != "all":
            convs = [c for c in convs if c["status"] != ARCHIVED]
        if params.get("tag"):
            want = set(params["tag"].split(","))
            convs = [c for c in convs if want & set(c["tag_list"])]
        if params.get("category"):
            convs = [c for c in convs if c["category"] == params["category"]]
        convs = sorted(convs, key=lambda c: c["created_at"], reverse=True)
        return self._paged([self._conv_json(b, c) for c in convs], params, "conversations")

    def _list_messages(self, b: FakeBrand, c: dict, params: dict):
        msgs = sorted(c["messages"], key=lambda m: m["created_at"], reverse=True)         # newest first, as the page says
        return self._paged([{**m, "conversation": {"slug": c["slug"], "subject": c["subject"]}} for m in msgs], params, "messages")

    def _create(self, b: FakeBrand, conv: Any):
        problems = []
        if not isinstance(conv, dict):
            return HeaderResponse(422, {"error": "conversation missing"})
        msg, user = conv.get("message") or {}, conv.get("user") or {}
        if not conv.get("subject"):
            problems.append("subject can't be blank")
        if conv.get("category") not in b.channels:
            problems.append("category is not a channel of this brand")
        if not isinstance(msg.get("body"), str) or not msg["body"].strip():
            problems.append("message body can't be blank")
        if not user.get("email"):
            problems.append("user email can't be blank")
        if "status" in conv and conv["status"] not in range(0, 10):
            problems.append("status is invalid")
        if problems:
            return HeaderResponse(422, {"errors": problems})
        slug = self._slug(b, conv["subject"])
        c = {"subject": conv["subject"], "slug": slug, "status": conv.get("status", 0), "created_at": self._stamp(),
             "tag_list": list(conv.get("tag_list") or []), "author": {"name": user.get("name", ""), "email": user["email"]},
             "category": conv["category"], "messages": [], "assignee": conv.get("assignee")}
        b.conversations[slug] = c
        b.order.append(slug)
        self._append(b, c, {**msg, "user": user})
        return HeaderResponse(201, self._conv_json(b, c))

    def _append(self, b: FakeBrand, c: dict, msg: dict) -> None:
        user = msg.get("user") or {}
        who = {"name": user.get("name", ""), "email": user.get("email") or b.email}
        urls = list(msg.get("attachments") or ([msg["attachment"]] if msg.get("attachment") else []))
        c["messages"].append({"body": msg["body"], "visibility": msg.get("visibility", 0), "origin": 7, "origin_id": msg.get("origin_id"),
                              "created_at": self._stamp(), "user": who,
                              "attachments": [{"file_file_name": u.rsplit("/", 1)[-1], "url": u} for u in urls]})
        if not msg.get("suppress_notifications"):
            self.notifications.append((b.name, c["slug"]))
        if who["email"] in b.staff and not msg.get("suppress_autoresolve") and msg.get("visibility", 0) == 0:
            c["status"] = 2                                           # a staff reply marks it Done unless told not to

    def _add_message(self, b: FakeBrand, c: dict, msg: Any):
        if not isinstance(msg, dict) or not isinstance(msg.get("body"), str) or not msg["body"].strip():
            return HeaderResponse(422, {"errors": ["body can't be blank"]})
        if msg.get("visibility", 0) not in (0, 1):
            return HeaderResponse(422, {"errors": ["visibility must be 0 or 1"]})
        self._append(b, c, msg)
        return HeaderResponse(201, {**c["messages"][-1], "conversation": {"slug": c["slug"]}})

    def _update(self, b: FakeBrand, c: dict, patch: dict):
        if "status" in patch:
            if patch["status"] not in range(0, 10):
                return HeaderResponse(422, {"errors": ["status is invalid"]})
            c["status"] = patch["status"]
        if "tag_list" in patch:
            c["tag_list"] = list(patch["tag_list"])
        return HeaderResponse(200, self._conv_json(b, c))
