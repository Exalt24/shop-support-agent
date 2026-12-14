# WhatsApp brain: ask ChatGPT or Claude about your WhatsApp groups, read only

Code in `whatsapp-brain/`. WAHA (the WEBJS engine) posts the messages of a few approved WhatsApp groups to a receiver, the receiver keeps them in PostgreSQL 17, and an MCP server answers five questions about them for Claude (stdio) and for a ChatGPT style remote client (streamable HTTP with a bearer token). Nothing in it can send a message. The risks and costs are in [whatsapp-limits.md](whatsapp-limits.md).

The five questions: what did I miss, who is waiting for a response from me, which tasks are still open and who owns them, what did someone say about a project last week, what needs my attention right now.

## How it runs

```
WAHA (WEBJS)  --signed webhook-->  receiver  -->  PostgreSQL 17  <--read only role--  MCP server  <--  Claude (stdio)
     ^                                  |                                                    ^------  remote client (HTTP + bearer)
     '--- GET messages, GET session ----'  (back-fill and the watchdog probe; both reads)
```

1. **Receiver** (`wabrain/webhook.py`). `POST /webhook/waha` checks WAHA's HMAC-SHA512 signature over the raw body, drops every chat that is not on the approved list before any database call, and writes the rest with `on conflict (msg_id) do nothing`, so the `message` and `message.any` copies of one message, a retried delivery and a back-fill overlap all land once. Sender, display name and time are stored as delivered. The owner's time zone is applied only when an answer is built.
2. **Disconnect handling** (`wabrain/ingest.py`, `backfill.py`, `watchdog.py`). Any session status other than WORKING opens a gap that starts at the last thing the receiver heard. Every answer is marked stale while a gap is open. When the session is WORKING again the receiver reads the gap back from WAHA, page by page, for each approved chat, with a 120 second overlap, and closes the gap only when that finished. A WAHA that was killed sends no status event at all, so a watchdog asks `GET /api/sessions/{session}` every few seconds and records UNREACHABLE the same way.
3. **MCP server** (`wabrain/mcp_server.py`). Seven tools, all declared read only: `what_did_i_miss`, `who_is_waiting_on_me`, `open_tasks`, `search_project`, `needs_attention`, and `search` and `fetch`, the two read only tools ChatGPT asks a connector for. Every answer opens with the data freshness line and cites each message as `[time | chat | sender] text`. The server connects to PostgreSQL as `wabrain_reader`, a role with `select` only, and every connection is also opened with `default_transaction_read_only=on`.
4. **Full text search** is a stored `tsvector` column with a GIN index, queried with `websearch_to_tsquery`.

## Run it

```
docker run -d --name wabrain-pg -e POSTGRES_PASSWORD=localsuper -e POSTGRES_DB=wabrain -p 54941:5432 postgres:17
./.venv/Scripts/python.exe -m pytest whatsapp-brain/tests -q        # its own command: the other conftest.py files collide
./.venv/Scripts/python.exe whatsapp-brain/demo_run.py               # the recorded demo, exits 1 if any check fails
```

To use it for real, create the tables and the read only role once (`WABRAIN_READER_PASSWORD=... python -m wabrain.db migrate`), start the receiver (`python -m wabrain.webhook`, which also runs the watchdog every `WABRAIN_WATCH_SECONDS`, 5 by default), and point WAHA's webhook at `http://<host>:8780/webhook/waha` with the same `hmac.key` as `WABRAIN_HMAC_KEY`.

Settings come from the environment (`whatsapp-brain/wabrain/config.py`): `WABRAIN_DSN`, `WABRAIN_READER_DSN`, `WABRAIN_HMAC_KEY` (WAHA's `hmac.key`), `WABRAIN_APPROVED_FILE` (a JSON list of `{chat_id, label}`), `WABRAIN_OWNER_IDS`, `WABRAIN_OWNER_ALIASES`, `WABRAIN_MCP_TOKEN`, `WAHA_URL`, `WAHA_API_KEY`. Keys have no default.

Claude Code, stdio:

```
claude mcp add whatsapp-brain -e WABRAIN_READER_DSN=... -e WABRAIN_OWNER_IDS=... -e WABRAIN_OWNER_ALIASES=... -- python -m wabrain.mcp_server stdio
```

Remote client, streamable HTTP at `/mcp`, bearer token required (the server refuses to start without one):

```
WABRAIN_MCP_TOKEN=... python -m wabrain.mcp_server http
```

## Where each shape comes from

Every external shape is written from a page saved in `docs/vendor-contract/`.

| Shape | Saved page |
|---|---|
| Webhook envelope (`id`, `timestamp` in milliseconds, `event`, `session`, `me`, `payload`, `engine`); payload `timestamp` in seconds | `waha-events.txt` "Event Payload" |
| `message` is incoming only, `message.any` is every message including the owner's own | `waha-events.txt` "message", "message.any" |
| `session.status` and the statuses STOPPED, STARTING, SCAN_QR_CODE, WORKING, FAILED | `waha-events.txt`, `waha-sessions.txt` |
| Webhook headers and HMAC-SHA512 of the raw body, with a worked example (`my-secret-key`) | `waha-events.txt` "HMAC authentication"; the example is a test (`test_contract.py`) |
| `GET /api/{session}/chats/{chatId}/messages` with `limit`, `offset`, `downloadMedia`, `filter.timestamp.gte`, `filter.fromMe` | `waha-chats.txt` "Get messages" |
| `X-Api-Key` header | `waha-security.txt` |
| Group ids end in `@g.us`; the group sender is `participant` | `waha-events.txt` |
| ChatGPT connector: public HTTPS endpoint, streamable HTTP at `/mcp`, `search` and `fetch` shapes, OAuth 2.1 for authenticated servers | `openai-mcp-server-guide.txt`, `openai-plugins-connect-and-test.txt`, `openai-plugins-authentication.txt`, `openai-help-custom-mcp-servers.txt` |

What the saved pages do not settle, and the stand-in chooses (a live run would settle each): a saved example of a group `message` event with `participant`, where the sender's display name sits (the stand-in uses `payload._data.notifyName`), the order of the REST list (the back-fill reads either order and pages until a short page), whether a REST id equals the webhook id (the stand-in makes them equal), and what REST answers while the session is not WORKING (the stand-in answers 422).

## What was tested against what

- The WAHA side is a stand-in written from the saved pages (`wabrain/waha_standin.py`), on a real socket. It is not WAHA. No real WhatsApp number was linked and no real group was read.
- The MCP server was exercised with the official `mcp` Python client in process, as a child process over stdio, and over streamable HTTP with a bearer header. A real `claude -p` run (Claude Code 2.1.346, signed in) registered the stdio server with `claude mcp add` in a scratch project and called `who_is_waiting_on_me`; the trimmed raw record is `docs/test-runs/2026-12-15-whatsapp-brain-claude-cli.txt`. It ran against invented messages, not a real WhatsApp account.
- ChatGPT: not tried with an account. The saved OpenAI pages say a ChatGPT connection needs a public HTTPS endpoint (or a Secure MCP Tunnel), streamable HTTP, and for a protected server an OAuth 2.1 flow. This server's HTTP transport takes a static bearer token, which suits any client that can send a header (the official MCP client, Claude Code with `--transport http --header`). Those pages do not describe a static bearer token as a ChatGPT sign in option, so putting this server behind ChatGPT needs either an OAuth layer in front of it or an anonymous read only deployment that is already limited to approved chats. Neither was built or tried. Per the saved help page, custom MCP connections in ChatGPT are for Business and Enterprise/Edu workspaces, set up by an admin or owner.

## The rules behind waiting and tasks

They are word rules, not understanding (`wabrain/rules.py`).

- A request is a message with a whole word phrase such as "please", "can you", "we need", "deadline", or one that starts `todo:`, `task:` or `action:`. A question is a message with a question mark.
- A message addresses the owner when it contains one of the owner's aliases as a whole word or an `@number` that matches the owner's WhatsApp number.
- Waiting on you: a message from someone else that is a question or a request and addresses the owner, in an approved chat where the owner has not written since.
- Open task: a request message, assigned to the person it addresses (the owner, or a person who wrote in the window and is named in it) or unassigned; closed by a later message from the assignee that contains a done word ("done", "sent", "fixed" and the like) or a check mark. An unassigned task is closed by a done message from someone other than the asker only when that person has no task of their own.
- What each rule gets wrong: a request without a trigger word is missed, a polite chat line ("can you believe it?") is taken as a request, a name that is not in the aliases is not seen, and a person who never wrote in the window cannot be named as an assignee. There is no reply-to link in the saved payloads, so "answered" means "the owner wrote in that chat afterwards", not "answered that question".

## Limits

- Edits and revocations of messages are not tracked.
- A WAHA that stops answering is noticed by the watchdog within its interval (5 seconds by default), not instantly, and messages that happen before the next probe are still recovered by the back-fill.
- The counters (`/stats`) are in memory and reset on restart. One receiver process, one WAHA session.
- Media is stored as a flag only, not the file.
- The receiver restart catch-up and the back-fill read the history WAHA still has; how far back that goes is NOT VERIFIED (see whatsapp-limits.md).
- An n8n flow in front of the receiver was not built: WAHA's signature is over the raw body, so a forwarding flow has to pass the body and the `X-Webhook-Hmac` header on unchanged.
