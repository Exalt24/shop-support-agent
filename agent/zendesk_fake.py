"""A FAKE Zendesk Support API, in process, for the tests. No network, no token, no account, no Zendesk anywhere.

It follows the shapes on the pages saved in docs/vendor-contract/zendesk-*.txt: Bearer or "{email}/token:{token}" Basic auth, show
ticket with include=users, list comments with cursor pagination (page[size], meta.has_more, meta.after_cursor), update ticket with a
comment object, additional_tags and safe_update with updated_stamp (a stale stamp answers 409), 429 with Retry-After and 503. It is
NOT Zendesk: it knows no triggers, SLAs, permissions or the real limits, and the day a live account answers differently, this file
was wrong.

Faults are scripted: `script(status, body, headers)` makes the next call answer that way, `drop()` fails the next call in transport,
`lose_response()` lets the next update be applied and then loses the answer (the case a recheck exists for), and `customer_writes()`
adds a customer comment between a read and the update (the case safe_update exists for).
"""
from __future__ import annotations

import base64
from typing import Any

from .zoho_crm import TransportError
from .zoho_fake import FakeResponse

CUSTOMER_ID, AGENT_ID = 111, 222


class HeaderResponse(FakeResponse):
    def __init__(self, status_code: int, body: Any, headers: dict | None = None):
        super().__init__(status_code, body)
        self.headers = headers or {}


def rate_limited(seconds: int = 3) -> tuple[int, Any, dict]:
    return 429, None, {"Retry-After": str(seconds)}


class FakeZendesk:
    def __init__(self, token: str = "tok", email: str | None = None, *, page_size_cap: int = 100):
        self._expected = ("Basic " + base64.b64encode(f"{email}/token:{token}".encode()).decode()) if email else "Bearer " + token
        self.tickets: dict[str, dict] = {}
        self.comments: dict[str, list[dict]] = {}
        self.calls: list[tuple[str, str, Any]] = []
        self._scripted: list[tuple[int, Any, dict]] = []
        self._drop = 0
        self._lose = 0
        self._race: list[tuple[str, str]] = []
        self._clock = 0
        self._cid = 1000
        self._cap = page_size_cap

    # -- setting the world up -----------------------------------------------------------------------------------------

    def add_ticket(self, ticket_id: str, message: str, *, email: str = "jane@example.com", status: str = "open") -> None:
        self._touch()
        self.tickets[ticket_id] = {"id": int(ticket_id), "status": status, "requester_id": CUSTOMER_ID, "tags": [],
                                   "updated_at": self._stamp(), "email": email}
        self.comments[ticket_id] = []
        self.add_comment(ticket_id, message, author_id=CUSTOMER_ID, public=True)

    def add_comment(self, ticket_id: str, body: str, *, author_id: int, public: bool = True) -> int:
        self._cid += 1
        self.comments[ticket_id].append({"id": self._cid, "author_id": author_id, "body": body, "plain_body": body, "public": public})
        self._touch()
        self.tickets[ticket_id]["updated_at"] = self._stamp()
        return self._cid

    def _touch(self) -> None:
        self._clock += 1

    def _stamp(self) -> str:
        return f"2026-12-05T10:{self._clock // 60:02d}:{self._clock % 60:02d}Z"

    # -- faults ---------------------------------------------------------------------------------------------------------

    def script(self, status: int, body: Any = None, headers: dict | None = None) -> None:
        self._scripted.append((status, body, headers or {}))

    def drop(self, times: int = 1) -> None:
        self._drop += times

    def lose_response(self, times: int = 1) -> None:
        self._lose += times

    def customer_writes(self, ticket_id: str, text: str) -> None:
        """The customer writes again right before the next update reaches Zendesk."""
        self._race.append((ticket_id, text))

    # -- reading the result ---------------------------------------------------------------------------------------------

    def notes(self, ticket_id: str, *, public: bool) -> list[str]:
        return [c["body"] for c in self.comments[ticket_id] if c["author_id"] == AGENT_ID and c["public"] is public]

    def tags(self, ticket_id: str) -> list[str]:
        return list(self.tickets[ticket_id]["tags"])

    def writes(self) -> int:
        return sum(1 for m, _, _ in self.calls if m == "PUT")

    # -- the wire ---------------------------------------------------------------------------------------------------------

    def request(self, method, url, *, headers, params=None, body=None):
        self.calls.append((method, url, body))
        if self._drop:
            self._drop -= 1
            raise TransportError("ConnectionReset")
        if self._scripted:
            status, payload, hdrs = self._scripted.pop(0)
            return HeaderResponse(status, payload, hdrs)
        if headers.get("Authorization") != self._expected:
            return HeaderResponse(401, {"error": "Couldn't authenticate you"})
        path = url.split(".zendesk.com", 1)[1] if ".zendesk.com" in url else url
        params = params or {}
        parts = path.strip("/").split("/")                      # api v2 tickets <id> [comments]
        if parts[:3] != ["api", "v2", "tickets"] or len(parts) < 4 or parts[3] not in self.tickets:
            return HeaderResponse(404, {"error": "RecordNotFound"})
        tid = parts[3]
        t = self.tickets[tid]
        if method == "GET" and len(parts) == 4:
            out: dict = {"ticket": {k: v for k, v in t.items() if k != "email"}}
            if "users" in (params.get("include") or ""):
                out["users"] = [{"id": CUSTOMER_ID, "email": t["email"]}]
            return HeaderResponse(200, out)
        if method == "GET" and parts[4:] == ["comments"]:
            size = min(int(params.get("page[size]", self._cap)), self._cap)
            start = int(params["page[after]"]) if params.get("page[after]") else 0
            page = self.comments[tid][start:start + size]
            more = start + size < len(self.comments[tid])
            meta = {"has_more": more, **({"after_cursor": str(start + size)} if more else {})}
            return HeaderResponse(200, {"comments": page, "meta": meta})
        if method == "PUT" and len(parts) == 4:
            return self._update(tid, (body or {}).get("ticket") or {})
        return HeaderResponse(404, {"error": "InvalidEndpoint"})

    def _update(self, tid: str, patch: dict):
        if self._race:
            rt, text = self._race.pop(0)
            self.add_comment(rt, text, author_id=CUSTOMER_ID, public=True)
        t = self.tickets[tid]
        if patch.get("safe_update") and patch.get("updated_stamp") != t["updated_at"]:
            return HeaderResponse(409, None)
        c = patch.get("comment")
        if c is not None:
            if not isinstance(c.get("body"), str) or not c["body"].strip() or not isinstance(c.get("public"), bool):
                return HeaderResponse(422, {"error": "UnprocessableEntity"})
            self.add_comment(tid, c["body"], author_id=AGENT_ID, public=c["public"])
        for tag in patch.get("additional_tags") or []:
            if tag not in t["tags"]:
                t["tags"].append(tag)
        t["updated_at"] = self._stamp()
        if self._lose:
            self._lose -= 1
            raise TransportError("ReadTimeout")
        return HeaderResponse(200, {"ticket": {"id": t["id"]}})
