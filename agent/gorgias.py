"""Gorgias helpdesk client: read tickets page by page and add a reply or an internal note to one.

Written from Gorgias's public API pages (developers.gorgias.com/reference: authentication, pagination, limitations, list-tickets,
create-ticket-message). Tested against a stand-in only, never a live Gorgias account.

  Auth: HTTP Basic, the account email as the user name and the API key as the password.
  Paging: cursor based; the next cursor is meta.next_cursor and is absent or null on the last page.
  Rate limit: a 429 carries Retry-After in seconds.
  Writing: a message without sent_datetime is SENT to the customer, so reply() is the only call that emails anyone, and note() uses the
  internal-note channel with public false. A write is never repeated after a timeout or a 5xx, because the message may already exist.
"""
from __future__ import annotations

import base64
import re
import time
from typing import Any, Callable, Iterator

from .zoho_crm import HttpxTransport, Transport, TransportError

MAX_PAGES = 1000
MAX_WAIT = 30.0


class GorgiasError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class GorgiasClient:
    def __init__(self, domain: str, email: str, api_key: str, transport: Transport | None = None,
                 sleep: Callable[[float], None] = time.sleep, attempts: int = 4):
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", domain or ""):
            raise ValueError("domain is the name before .gorgias.com")
        if not email or not api_key:
            raise ValueError("email and api_key are both required")
        self._base = f"https://{domain}.gorgias.com/api"
        token = base64.b64encode(f"{email}:{api_key}".encode()).decode()
        self._headers = {"Authorization": "Basic " + token, "Accept": "application/json"}
        self._transport = transport or HttpxTransport()
        self._sleep = sleep
        self._attempts = attempts

    def _call(self, method: str, path: str, *, params=None, body=None) -> Any:
        read = method == "GET"
        for attempt in range(1, self._attempts + 1):
            try:
                response = self._transport.request(method, self._base + path, headers=self._headers, params=params, body=body)
            except TransportError as e:
                if not read or attempt == self._attempts:
                    raise GorgiasError(f"no answer from Gorgias ({e})") from e
                self._sleep(min(2.0 ** attempt, MAX_WAIT))
                continue
            status = response.status_code
            # A 429 was refused before it was processed, so even a write is safe to send again.
            if attempt < self._attempts and (status == 429 or (read and status >= 500)):
                self._sleep(self._wait(response, attempt))
                continue
            if status >= 300:
                raise GorgiasError(f"Gorgias answered {status} to {method} {path}", status)
            return response.json()
        raise GorgiasError("no attempts allowed")

    @staticmethod
    def _wait(response, attempt: int) -> float:
        headers = getattr(response, "headers", None) or {}
        raw = headers.get("Retry-After", headers.get("retry-after"))
        try:
            return min(max(float(raw), 0.0), MAX_WAIT)
        except (TypeError, ValueError):
            return min(2.0 ** attempt, MAX_WAIT)

    def tickets(self, limit: int = 30) -> Iterator[dict]:
        if not 1 <= limit <= 100:
            raise ValueError("limit is 1 to 100")
        params: dict[str, str] = {"limit": str(limit), "order_by": "created_datetime:desc"}
        seen: set[str] = set()
        for _ in range(MAX_PAGES):
            page = self._call("GET", "/tickets", params=dict(params))
            yield from page.get("data") or []
            cursor = (page.get("meta") or {}).get("next_cursor")
            if not cursor:
                return
            if cursor in seen:
                raise GorgiasError("Gorgias repeated a cursor")
            seen.add(cursor)
            params["cursor"] = cursor
        raise GorgiasError("too many pages")

    def ticket(self, ticket_id: int) -> dict:
        """One ticket with its messages; the list leaves them out."""
        return self._call("GET", f"/tickets/{int(ticket_id)}")

    def reply(self, ticket_id: int, text: str, *, from_email: str, to_email: str, subject: str = "") -> dict:
        """Send an email reply to the customer."""
        source = {"type": "email", "from": {"address": from_email}, "to": [{"address": to_email}]}
        return self._message(ticket_id, text, channel="email", public=True, source=source,
                             sender={"email": from_email}, receiver={"email": to_email}, subject=subject)

    def note(self, ticket_id: int, text: str, *, author_email: str) -> dict:
        """Add an internal note the customer never sees, for a person to check a drafted answer."""
        return self._message(ticket_id, text, channel="internal-note", public=False, source={"type": "internal-note"},
                             sender={"email": author_email})

    def _message(self, ticket_id: int, text: str, **fields) -> dict:
        if not text.strip():
            raise ValueError("an empty message is not sent")
        body = {"body_text": text, "from_agent": True, "via": "api"}
        body.update({k: v for k, v in fields.items() if v != ""})
        return self._call("POST", f"/tickets/{int(ticket_id)}/messages", body=body)
