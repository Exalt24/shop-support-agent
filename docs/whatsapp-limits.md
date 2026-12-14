# WhatsApp brain: risks, limits and costs

Read on 2026-12-15 from the pages saved in `docs/vendor-contract/`. Where a claim has no saved page behind it, it says NOT VERIFIED.

## Which way the connection runs, and the risk that comes with it

The brain reads group chats through WAHA, an unofficial gateway. WAHA is a Node.js layer on top of community WhatsApp libraries, and the WEBJS engine "uses Puppeteer to run a real instance of Whatsapp Web to avoid getting blocked" (`waha-engine-webjs.txt`). It is not a Meta product, and WhatsApp can restrict a number that is linked this way.

What the saved pages say about restriction and bans:

- WAHA's own page is headed "How to Avoid Blocking" and carries a warning for WEBJS: "Read the article before using WEBJS engine" (`waha-engine-webjs.txt`, `waha-how-to-avoid-blocking.txt`).
- Before an outright ban WhatsApp can shadow restrict an account that messages too many new contacts. Sending to new contacts fails with error 463 "while the session stays connected and WORKING" (`waha-how-to-avoid-blocking.txt`, "Reachout Timelock"). A separate per cycle quota fails with error 475 (same page, "Message Capping").
- The page's guidance is built around outgoing messages: "you should never initiate a conversation" and "Being tagged as spam a few times (5-10) will get you banned" (`waha-how-to-avoid-blocking.txt`).

The symptom "Can't link new devices right now" when scanning the QR code again: NOT VERIFIED. No saved WAHA page mentions it, and a search of WhatsApp's help center on 2026-12-15 returned no page with that text. Treat it as a reported symptom of a number WhatsApp is not accepting new links for, and do not rely on it.

## What this build does to keep that risk small

- It never sends. There is no send tool, no send endpoint, and the only two WAHA calls in the code are `GET /api/{session}/chats/{chatId}/messages` and `GET /api/sessions/{session}`. A test (`whatsapp-brain/tests/test_read_only.py`) scans the source for any other call and fails the run if it finds one. The two outgoing message risks on WAHA's page (new contacts, spam reports) both need a send.
- It reads only the approved chats, and it drops anything else before it reaches the database.
- A number that only receives and reads is not the case WAHA's page describes, but that is a judgement, not a promise: the saved pages never say that a read only account is safe, and linking a number to an unofficial gateway is the risk in itself. Use a number the owner can afford to have restricted, and not the only line a business depends on.
- Do not restart, log out or re-pair the session to fix a restriction ("it does not lift the restriction", `waha-sessions.txt`). The watchdog marks the data stale and waits.

## The official alternative, stated exactly

Meta's page `meta-whatsapp-cloud-api-groups.txt` (saved 2026-12-15, "Updated: Oct 15, 2026") says:

- "The Groups API is now open to all businesses with an Official Business Account (OBA)."
- "Groups are an invite-only experience where participants join using a group invite link you send them."
- "Max groups you can create: 10,000 per business number."
- "Groups are not available for WhatsApp Business app phone numbers and phone numbers onboarded to Multi-solution Conversations."

So the Cloud API can have groups now, but they are groups the business creates through the API and people join by invite link. The saved page does not describe reading the ordinary group chats a person already belongs to, which is what this brief asks for. The page I saved is the Groups overview only; its get started and limits subpages returned 404, so participant limits beyond what is quoted above are NOT VERIFIED here. The Cloud API route also needs the business verification and the Official Business Account status the page names. For an existing group on a personal or WhatsApp Business app number there is no official route in the saved material, which is why this build uses WAHA, and why the risk above stays.

## History limit

How far back WAHA can read is NOT VERIFIED from the saved pages. What they do say:

- `GET /api/messages` and the per chat route are described as the way to "read messages from the history" (`waha-receive-messages.txt`), with `limit`, `offset` and timestamp filters (`waha-chats.txt`).
- One saved passage mentions "the history sync" that happens when a session is linked, in the context of group tags (`waha-events.txt`). It does not say how much history that is.
- The saved storage page says session data lives in files under `/app/.sessions` unless another storage is configured, and that this directory must be mounted to keep the session (`waha-storages.txt`).

None of that states a message count or a date limit for WEBJS. The build therefore does not assume history exists before the moment of linking: the back-fill asks WAHA only for the window after the last thing the receiver heard, and a brand new database imports only the days you choose (`WABRAIN_INITIAL_DAYS`, default 0). A live run against a real linked number would settle the real limit; none was done.

## Costs (prices read 2026-12-15, from saved pages)

| Item | Figure | Source |
|---|---|---|
| WAHA | Free since 2026.6.1 ("everything is part of WAHA Core"); an optional Community tier at $5 per month | `waha-faq.txt`, `waha-engine-webjs.txt` |
| Claude Pro | $17 per month billed annually ($200 up front), $20 if billed monthly; Claude Code is included in paid plans | `anthropic-claude-pricing.txt` |
| ChatGPT Plus | shown as 1,100 pesos per month on the Philippine page | `openai-chatgpt-pricing.txt` |
| ChatGPT Business | price not captured: NOT VERIFIED | |
| Hetzner server | page is script rendered and the saved text has no prices: NOT VERIFIED | `hetzner-cloud.txt` |
| PostgreSQL 17 | free software; the hosting figure is the Hetzner line above | |

A custom MCP server connection in ChatGPT is, per the saved help page, "available for ChatGPT Business and Enterprise/Edu customers on ChatGPT web", and only admins and owners create it (`openai-help-custom-mcp-servers.txt`). A Plus plan is not on that list.

## What the answers cannot know

- Waiting and task answers come from word rules (a request phrase, a question mark, the owner's name or number, a done word), not from understanding. They say "looks like", and the rules are in `docs/whatsapp-brain.md`.
- Edited and deleted messages are not tracked: the saved event pages describe them, and this build does not use those events.
- A task assignee is only known for someone who wrote in the window.
- The counters are in memory and one process runs the receiver.
