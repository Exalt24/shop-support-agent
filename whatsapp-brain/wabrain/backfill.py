"""Back-fill: after a gap, ask WAHA for the messages of each approved chat and store the ones we do not have.

The only WAHA call here is `GET /api/{session}/chats/{chatId}/messages` (docs/vendor-contract/waha-chats.txt). It is a read. The class has
no way to call a send endpoint, and tests/test_read_only.py checks that no other method or path appears in this package.

The saved page does not say how the list is ordered, so nothing here depends on order. It pages the way the page says to ("increase it
always for limit amount, even if you get less messages") and stops on a page shorter than the limit.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

import httpx

from .ingest import Ingest

PAGE_LIMIT = 100
MAX_PAGES = 500


class BackfillError(Exception):
    pass


class WahaReader:
    """A read only client. Its single method issues GET."""

    def __init__(self, base_url: str, api_key: str = "", *, session: str = "default", timeout: float = 15.0,
                 transport: httpx.BaseTransport | None = None):
        headers = {"X-Api-Key": api_key} if api_key else {}
        self._http = httpx.Client(base_url=base_url.rstrip("/"), headers=headers, timeout=timeout, transport=transport)
        self.session = session

    def messages(self, chat_id: str, *, limit: int, offset: int, since_ts: int) -> list[dict[str, Any]]:
        path = "/api/%s/chats/%s/messages" % (quote(self.session, safe=""), quote(chat_id, safe=""))
        try:
            r = self._http.get(path, params={"limit": limit, "offset": offset, "downloadMedia": "false",
                                             "filter.timestamp.gte": since_ts})
        except httpx.HTTPError as e:
            raise BackfillError("WAHA unreachable: %s" % type(e).__name__) from e
        if r.status_code != 200:
            raise BackfillError("WAHA answered %d" % r.status_code)
        data = r.json()
        if not isinstance(data, list):
            raise BackfillError("WAHA returned something other than a list")
        return data

    def session_status(self) -> str:
        """`GET /api/sessions/{session}` (docs/vendor-contract/waha-sessions.txt): the status the server reports for the session."""
        try:
            r = self._http.get("/api/sessions/%s" % quote(self.session, safe=""))
        except httpx.HTTPError as e:
            raise BackfillError("WAHA unreachable: %s" % type(e).__name__) from e
        if r.status_code != 200:
            raise BackfillError("WAHA answered %d" % r.status_code)
        status = r.json().get("status") if isinstance(r.json(), dict) else None
        if not isinstance(status, str):
            raise BackfillError("WAHA returned no session status")
        return status

    def close(self) -> None:
        self._http.close()


class Backfiller:
    def __init__(self, ingest: Ingest, waha: WahaReader, *, overlap_seconds: int = 120, page_limit: int = PAGE_LIMIT):
        self.ingest, self.waha = ingest, waha
        self.overlap_seconds, self.page_limit = overlap_seconds, page_limit

    def run(self, gap_id: int) -> dict:
        """Fill one gap. Safe to run twice and to run while live webhooks keep arriving: every message goes through the
        same one-row-per-id insert as a webhook does."""
        ing = self.ingest
        with ing._lock:
            claimed = ing._db().execute(
                "update gaps set backfill_started_at = now(), last_error = null where id = %s and backfilled_at is null "
                "and (backfill_started_at is null or last_error is not null) returning started_at", (gap_id,)).fetchone()
        if claimed is None:
            return {"skipped": True, "gap": gap_id}
        since = int((claimed["started_at"] - timedelta(seconds=self.overlap_seconds)).timestamp())
        fetched = inserted = duplicates = 0
        try:
            for chat_id in ing.approved:
                offset = 0
                for _ in range(MAX_PAGES):
                    page = self.waha.messages(chat_id, limit=self.page_limit, offset=offset, since_ts=since)
                    for item in page:
                        fetched += 1
                        if not isinstance(item, dict):
                            continue
                        item = dict(item)
                        item.setdefault("from", chat_id)
                        outcome = ing.store_message(item, None, source="backfill")
                        if outcome == "stored":
                            inserted += 1
                        elif outcome == "duplicate":
                            duplicates += 1
                    if len(page) < self.page_limit:
                        break
                    offset += self.page_limit
        except Exception as e:  # a failed attempt leaves the gap open with its reason, so the next WORKING event or restart retries
            reason = str(e) if isinstance(e, BackfillError) else type(e).__name__
            with ing._lock:
                ing._db().execute("update gaps set last_error = %s where id = %s", (reason, gap_id))
            ing.counters["backfill_failed"] += 1
            return {"error": reason, "gap": gap_id, "fetched": fetched, "inserted": inserted}
        with ing._lock:
            ing._db().execute("update gaps set backfilled_at = %s, fetched = %s, inserted = %s, duplicates = %s where id = %s",
                              (datetime.now(timezone.utc), fetched, inserted, duplicates, gap_id))
        ing.counters["backfill_done"] += 1
        return {"gap": gap_id, "fetched": fetched, "inserted": inserted, "duplicates": duplicates}
