"""The receiver WAHA posts its webhooks to. Three routes, none of which sends anything:

    POST /webhook/waha   signed WAHA events in (message, message.any, session.status)
    GET  /health         is the process up
    GET  /stats          the counters, including how many unapproved messages were dropped

The signature is the one WAHA documents (docs/vendor-contract/waha-events.txt, "HMAC authentication"): X-Webhook-Hmac is the HMAC-SHA512
of the raw request body with the webhook's `hmac.key`, as hex. A request without a valid one gets 401 and is not parsed.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import threading
from contextlib import asynccontextmanager

import anyio
import uvicorn
from fastapi import BackgroundTasks, FastAPI, Request, Response

from .backfill import Backfiller, WahaReader
from .config import Settings
from .ingest import Ingest
from .watchdog import Watchdog


def sign(key: str, body: bytes) -> str:
    return hmac.new(key.encode("utf-8"), body, hashlib.sha512).hexdigest()


def signature_ok(key: str, body: bytes, header: str | None) -> bool:
    return bool(header) and hmac.compare_digest(sign(key, body), header.strip().lower())


def create_app(ingest: Ingest, backfiller: Backfiller | None, hmac_key: str, *, catchup_on_start: bool = False,
               initial_days: int = 0) -> FastAPI:
    if not hmac_key:
        raise ValueError("a webhook hmac key is required: the receiver does not accept unsigned events")

    def catch_up() -> None:
        gap = ingest.open_catchup_gap(initial_days=initial_days)
        if gap is not None and backfiller is not None:
            backfiller.run(gap)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        ingest.sync_approved()
        if catchup_on_start:
            threading.Thread(target=catch_up, daemon=True).start()
        yield
        ingest.close()

    app = FastAPI(title="whatsapp-brain receiver", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.post("/webhook/waha")
    async def webhook(request: Request, background: BackgroundTasks) -> Response:
        body = await request.body()
        if not signature_ok(hmac_key, body, request.headers.get("x-webhook-hmac")):
            ingest.counters["rejected_signature"] += 1
            return Response(status_code=401)
        try:
            event = json.loads(body)
        except ValueError:
            ingest.counters["rejected_shape"] += 1
            return Response(status_code=400)
        outcome = await anyio.to_thread.run_sync(ingest.handle_event, event)
        gap = outcome.get("backfill_gap")
        if gap is not None and backfiller is not None:
            background.add_task(backfiller.run, gap)
        return Response(status_code=200)

    @app.get("/health")
    async def health() -> dict:
        return {"ok": True}

    @app.get("/stats")
    async def stats() -> dict:
        return dict(ingest.counters)

    return app


def main() -> None:
    s = Settings.from_env()
    ingest = Ingest(s.dsn, s.approved, schema=s.schema, session=s.session)
    waha = WahaReader(s.waha_url, s.waha_api_key, session=s.session)
    backfiller = Backfiller(ingest, waha)
    app = create_app(ingest, backfiller, s.hmac_key, catchup_on_start=True,
                     initial_days=int(os.environ.get("WABRAIN_INITIAL_DAYS", "0")))
    Watchdog(ingest, waha, backfiller, interval=float(os.environ.get("WABRAIN_WATCH_SECONDS", "5"))).start()
    uvicorn.run(app, host=os.environ.get("WABRAIN_HOST", "127.0.0.1"), port=int(os.environ.get("WABRAIN_PORT", "8780")))


if __name__ == "__main__":
    main()
