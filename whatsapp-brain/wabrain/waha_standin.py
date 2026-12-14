"""A stand-in for a WAHA server (WEBJS engine), written from the saved WAHA pages in docs/vendor-contract/waha-*.txt. It is not WAHA.

What it reproduces, each with its source page:

* Webhook delivery of the `message`, `message.any` and `session.status` events: the envelope (id, timestamp in milliseconds, event, session, me,
  payload, engine, environment) and the payload fields (waha-events.txt, "Event Payload", "message", "session.status"). `message` is sent for
  incoming messages, `message.any` for every message including our own (waha-events.txt, "message.any"), so one incoming message arrives twice
  under the same id, as it can on a real server.
* The webhook headers X-Webhook-Request-Id, X-Webhook-Timestamp, X-Webhook-Hmac (HMAC-SHA512 of the raw body, hex) and X-Webhook-Hmac-Algorithm
  (waha-events.txt, "Headers" and "HMAC authentication"), and webhook retries with a constant delay.
* `GET /api/{session}/chats/{chatId}/messages` with limit, offset, downloadMedia and filter.timestamp.gte / lte / filter.fromMe
  (waha-chats.txt, "Get messages"), and `GET /api/sessions/{session}` (waha-sessions.txt).
* `X-Api-Key` on every API call when a key is configured (waha-security.txt).
* `POST /api/sendText` exists so a test can prove nobody calls it: every call is recorded in `sent_attempts`.

What the pages do not say, and what the stand-in chooses (a live run would settle each): the order of the messages list (newest first by default,
`order="asc"` for the other way), the shape of a group message in the REST list (the same as the webhook), what a REST call returns while the
session is not WORKING (422), and how the sender's display name is carried (`payload._data.notifyName`, the WEBJS engine's raw field).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import threading
import time
from typing import Any, Callable

import httpx
from fastapi import FastAPI, Header, HTTPException, Query, Request

from .servers import ServerThread

ENGINE = "WEBJS"


def sign(key: str, body: bytes) -> str:
    """HMAC-SHA512 of the raw body, hex (waha-events.txt, "HMAC authentication"). Written here on purpose, not imported from the receiver."""
    return hmac.new(key.encode("utf-8"), body, hashlib.sha512).hexdigest()


class World:
    """Everything said in every chat. It belongs to WhatsApp, not to WAHA, so it keeps growing while the stand-in is down."""

    def __init__(self, me_id: str = "639000000001@c.us", me_name: str = "Owner"):
        self.me_id, self.me_name = me_id, me_name
        self.chats: dict[str, str] = {}
        self.messages: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def add_chat(self, chat_id: str, name: str) -> None:
        self.chats[chat_id] = name

    def say(self, chat_id: str, sender_id: str, sender_name: str, body: str, ts: float, *, from_me: bool = False,
            msg_id: str | None = None, has_media: bool = False) -> dict[str, Any]:
        suffix = msg_id or secrets.token_hex(8).upper()
        mid = "%s_%s_%s%s" % ("true" if from_me else "false", chat_id, suffix, "" if from_me else "_" + sender_id)
        payload: dict[str, Any] = {"id": mid, "timestamp": ts, "from": self.me_id if from_me else chat_id, "fromMe": from_me,
                                   "to": chat_id if from_me else self.me_id, "body": body, "hasMedia": has_media,
                                   "ack": 3 if from_me else 1, "_data": {"notifyName": self.me_name if from_me else sender_name}}
        if not from_me:
            payload["participant"] = sender_id
        with self._lock:
            self.messages.append({"chat": chat_id, "payload": payload})
        return payload

    def history(self, chat_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return [m["payload"] for m in self.messages if m["chat"] == chat_id]


class StandIn:
    def __init__(self, world: World, hook_url: str, hmac_key: str, *, session: str = "default", api_key: str = "",
                 order: str = "desc", retries: int = 3, retry_delay: float = 0.05, clock: Callable[[], float] = time.time):
        self.world, self.hook_url, self.hmac_key, self.session = world, hook_url, hmac_key, session
        self.api_key, self.order, self.retries, self.retry_delay, self.clock = api_key, order, retries, retry_delay, clock
        self.status = "STOPPED"
        self.statuses: list[dict[str, Any]] = []
        self.sent_attempts: list[Any] = []
        self.deliveries: list[dict[str, Any]] = []
        self.rest_calls: list[dict[str, Any]] = []
        self.server: ServerThread | None = None
        self.app = self._build()

    # ---- life cycle --------------------------------------------------------------------------------------------------
    def start(self, port: int = 0) -> "StandIn":
        """Bring the server up on a real socket and go through the documented start-up statuses to WORKING."""
        self.server = ServerThread(self.app, port).start()
        self.set_status("STARTING")
        self.set_status("WORKING")
        return self

    def stop(self) -> None:
        """Kill it: the socket closes, so webhooks stop and REST calls are refused. The world keeps going."""
        if self.server is not None:
            self.server.stop()
            self.server = None
        self.status = "STOPPED"

    @property
    def url(self) -> str:
        assert self.server is not None
        return self.server.url

    # ---- webhooks out ---------------------------------------------------------------------------------------------------
    def _envelope(self, event: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {"id": "evt_" + secrets.token_hex(14), "timestamp": int(self.clock() * 1000), "event": event, "session": self.session,
                "metadata": {}, "me": {"id": self.world.me_id, "pushName": self.world.me_name}, "payload": payload,
                "environment": {"tier": "CORE", "version": "2026.6.1", "engine": ENGINE}, "engine": ENGINE}

    def deliver(self, event: dict[str, Any]) -> bool:
        """POST one event to the receiver, signed, with retries. Returns whether any attempt got a 2xx."""
        body = json.dumps(event, separators=(",", ":")).encode("utf-8")
        headers = {"Content-Type": "application/json", "X-Webhook-Request-Id": secrets.token_hex(8),
                   "X-Webhook-Timestamp": str(int(self.clock() * 1000)), "X-Webhook-Hmac": sign(self.hmac_key, body),
                   "X-Webhook-Hmac-Algorithm": "sha512"}
        for attempt in range(1, self.retries + 1):
            try:
                r = httpx.post(self.hook_url, content=body, headers=headers, timeout=10)
                self.deliveries.append({"event": event["event"], "id": event["payload"].get("id"), "attempt": attempt, "status": r.status_code})
                if 200 <= r.status_code < 300:
                    return True
            except httpx.HTTPError as e:
                self.deliveries.append({"event": event["event"], "id": event["payload"].get("id"), "attempt": attempt, "error": type(e).__name__})
            time.sleep(self.retry_delay)
        return False

    def set_status(self, status: str) -> None:
        self.status = status
        self.statuses = (self.statuses + [{"status": status, "timestamp": int(self.clock() * 1000)}])[-3:]
        self.deliver(self._envelope("session.status", {"status": status, "statuses": list(self.statuses), "data": None}))

    def say(self, chat_id: str, sender_id: str, sender_name: str, body: str, ts: float, **kw: Any) -> dict[str, Any]:
        """A message happens in WhatsApp. If WAHA is up and WORKING it is delivered; otherwise it only reaches the world."""
        payload = self.world.say(chat_id, sender_id, sender_name, body, ts, **kw)
        if self.server is not None and self.status == "WORKING":
            if not payload["fromMe"]:
                self.deliver(self._envelope("message", payload))
            self.deliver(self._envelope("message.any", payload))
        return payload

    # ---- the REST API --------------------------------------------------------------------------------------------------
    def _build(self) -> FastAPI:
        app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

        def check(key: str | None) -> None:
            if self.api_key and key != self.api_key:
                raise HTTPException(401, "bad api key")

        @app.get("/api/sessions/{session}")
        def get_session(session: str, x_api_key: str | None = Header(default=None)):
            check(x_api_key)
            return {"name": session, "status": self.status, "config": {}, "engine": {"engine": ENGINE}}

        @app.get("/api/{session}/chats/{chat_id:path}/messages")
        def get_messages(session: str, chat_id: str, request: Request, limit: int = 10, offset: int = 0,
                         ts_gte: int | None = Query(default=None, alias="filter.timestamp.gte"),
                         ts_lte: int | None = Query(default=None, alias="filter.timestamp.lte"),
                         from_me: bool | None = Query(default=None, alias="filter.fromMe"),
                         x_api_key: str | None = Header(default=None)):
            check(x_api_key)
            self.rest_calls.append({"chat": chat_id, "limit": limit, "offset": offset, "gte": ts_gte})
            if self.status != "WORKING":
                raise HTTPException(422, "session status is not WORKING")
            rows = [m for m in self.world.history(chat_id)
                    if (ts_gte is None or m["timestamp"] >= ts_gte) and (ts_lte is None or m["timestamp"] <= ts_lte)
                    and (from_me is None or m["fromMe"] == from_me)]
            rows.sort(key=lambda m: m["timestamp"], reverse=(self.order == "desc"))
            return rows[offset:offset + limit]

        @app.post("/api/sendText")
        async def send_text(request: Request):
            self.sent_attempts.append(await request.json())
            return {"id": "true_x_SENT"}

        return app
