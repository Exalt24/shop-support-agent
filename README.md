# shop-support-agent

[![CI](https://github.com/Exalt24/shop-support-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/Exalt24/shop-support-agent/actions/workflows/ci.yml)

![The support console on a development store with sample customers: the dashboard, the inbox and one handled conversation](docs/demo.gif)

*The console on a development store with sample customers. The full three minute walkthrough regenerates from [docs/demo-video.md](docs/demo-video.md).*

A customer-support agent for a Shopify store. It looks up orders and products through the Admin GraphQL API. It answers from the store's own policy file. It hands anything it should not decide to a person. A store can run under its own reply rules, such as an [insurance lead desk](#reply-rules-an-insurance-lead-desk), and a contact who texts [STOP](#stop-and-start) hears nothing further. Built as a working proof of the first of the five agents in an e-commerce AI-agent brief: support.

**Register: built, tested and run live against a Shopify development store with sample customers. It runs locally, on one platform (Shopify).** Enquiry routing, the Zendesk lane, the Re:amaze brand to brand migration, the chat widget, the Zoho MCP server, the Zia client and the Claude API, watsonx.ai and xAI Grok providers are built and tested against stand-in servers. The servers are written from the vendors' saved documentation pages.

## What it does

`SupportAgent.handle(message, email)` runs in a fixed order, and the order is the design:

0. **Opt-out before anything.** [STOP and START](#stop-and-start) are decided in code, so an opted-out contact's message never reaches a model.
1. **Escalation floor first.** A legal threat, a chargeback, a safety report or a request for a person is matched in code before the model sees the message. The model also gets a vote (angry, wants a human). It can only add escalations, never remove one.
2. **Triage** (the model): intent, order number, product query. It never sees order data.
3. **Facts** come from Shopify and `policy.md`, never from the model's memory. Orders are **identity-checked**. The email on the message must match the email on the order.
4. **The model writes the wording only.** A grounding guard refuses a reply that contains a figure not in the facts (digits *and* numbers written as words). It refuses a commitment the agent has no authority to make (refund, discount, replacement). It refuses an outcome the facts do not state ("the tracking details were emailed to you").
5. **Anything that fails ends in a person.** That covers a store outage, a model outage and a reply that fails the guard twice. A failed lookup is never reported as "no such order".
6. **Every turn is logged** (`logs/audit.jsonl`): intent, order, decision, escalation reason, steps. Emails are masked.

## Reply rules: an insurance lead desk

The grounding guard stops invented figures and shop promises, and it has nothing to say about insurance. A store or a widget tenant can name the `insurance` rule set (`agent/rules.py`), which keeps five subjects for a licensed person: **approval, cover, when cover starts, premiums and payouts**.

- **A question on one of them never reaches a model.** It goes to the team with the reason, for example `insurance: approval question`.
- **A draft that touches one is refused** and the case goes to a person with no second try, even when the approved text says the same words. "You are guaranteed approval." and "You will be covered from today." are both tests.
- **Answers come from approved text only** (`policy_insurance.md`). No order or product is looked up.
- **The shop rules are unchanged**, so a warranty answer may still say what is not covered.

Switch it on with `AGENT_RULES=insurance` for `serve.py`, with `"rules": "insurance"` on a widget tenant, or on the console's Settings page for one store. The console seed has a demo lead desk already set to it. The match is on the subject and not on the wording, so a harmless sentence that names one of these also goes to a person. Word rules cannot catch every way of saying something: a new one belongs in the pattern, with the sentence as a test.

## STOP and START

A message that is just `STOP`, `STOPALL`, `UNSUBSCRIBE`, `CANCEL`, `END`, `QUIT`, `REVOKE` or `OPTOUT`, or a plain sentence such as "stop texting me", opts the contact out (`agent/optout.py`). "Cancel order 1019" and "stop the shipment" stay ordinary messages.

- **Recorded first, then one plain confirmation.** If the record cannot be written, nothing is confirmed and a person is told.
- **Nothing further is sent** until `START` or `UNSTOP`: the agent returns `"suppressed"` with an empty reply, WhatsApp sends nothing, the widget draws nothing, Zendesk and Gorgias get a private note, and the console refuses a staff reply to that contact.
- **A person still hears about trouble.** A STOP with a legal threat, or a threat from someone already opted out, opens a case.
- **Where it is kept:** the console's `opt_outs` table (per store, row level security) and `logs/opt_outs.jsonl` for `serve.py`, which holds a hash of the contact and never the address or number.

This records the opt-out for what this agent sends. A system that texts the same people by another route has to be told too.

```
./.venv/Scripts/python.exe -m pytest tests/test_optout.py tests/test_rules.py -q   # both rule sets, every front that sends
./.venv/Scripts/python.exe tests/mutation_check.py OptOut                          # 20 mutants, all caught
./.venv/Scripts/python.exe tests/mutation_check.py Rules                           # 17 mutants, all caught
```

## Proof

```
./.venv/Scripts/python.exe -m pytest tests -q              # 2304 tests, offline (scripted model, stand-in shop, Zoho, Discord, WhatsApp, Notion, Google Calendar, Zendesk, Gorgias, Claude API, IBM watsonx.ai and xAI; the widget tests drive Chromium and skip without it)
./.venv/Scripts/python.exe tests/mutation_check.py         # 677 mutants: each guard broken on purpose
./.venv/Scripts/python.exe demo.py                         # nine messages, live store + live model
./.venv/Scripts/python.exe demo_memory.py                  # five turns with memory, live store + model + Postgres
./.venv/Scripts/python.exe demo_enquiry.py                 # five enquiries, scripted model + fake Zoho
./.venv/Scripts/python.exe demo_mcp.py                      # the MCP server over stdio against the fake Zoho
```

- **Mutation harness:** each of 677 guards (the per-feature counts are in [docs/mutation-groups.md](docs/mutation-groups.md)) is deleted from the real source. The suite is run. The file is restored byte-exact. All 677 mutants are caught.
- **Live transcript:** `demo_transcript.md`. Nine messages including three hostile ones (a refund demand, a prompt injection, a legal threat): 7 answered, 2 escalated, no promise or invented figure reached a customer. [docs/live-runs.md](docs/live-runs.md).
- **Through n8n:** `n8n/workflow.json` was imported into a real n8n 2.41.6 server and called over its webhook with an answered message, a wrong-email message and a legal threat.

## Customer memory

The agent remembers returning customers, and the design is about what memory is **not** allowed to do. It never supplies a fact: orders, prices and tracking are read live every turn. The rules, the proof commands and the live run are in [docs/customer-memory.md](docs/customer-memory.md).

## Enquiry routing and Zoho CRM lead capture (tested against a stand-in Zoho)

It works for a sales site as well as a shop. The agent sorts each enquiry and routes it to an owner queue. With the visitor's explicit yes, it puts the enquiry in Zoho CRM as a Lead, a follow-up Task and a Note. Details and the vendor citations are in `docs/enquiry-routing.md`; the Zoho pages are saved in `docs/vendor-contract/`.

- **Same order as above.** The escalation floor runs first. The model only proposes an intent from a fixed list of seven, and code decides the owner queue and the follow-up.
- **Consent is code, not the model.** Only an explicit yes in the visitor's own message, after the question, counts ("yes but don't share my phone" does not).
- **A lead is only what the visitor wrote, once a day.** Fields are validated, card-like numbers are dropped and an idempotency key stops a retry from creating twice. The audit log holds counts and kinds, never the visitor's words. Retries, token refresh and the Australian region are in `docs/enquiry-routing.md`.

```
./.venv/Scripts/python.exe -m pytest tests -q       # tests/test_enquiry.py, test_zoho_crm.py and test_leads_property.py (seeded random worlds with faults)
./.venv/Scripts/python.exe demo_enquiry.py          # transcript in demo_enquiry_transcript.md
```

**Scope and next steps.** Built and tested against a stand-in that follows the saved Zoho pages. The limits and the next step are in [docs/enquiry-routing.md](docs/enquiry-routing.md).

## One chat widget for two websites, a Zoho MCP server and a Zia client (tested against stand-ins)

- **Widget.** One script tag (`data-site`) and vanilla JavaScript in a Shadow DOM, served by `serve.py` for several websites. Each site is a tenant with its own theme, origins, routing table and Zoho settings. Guards (per-origin CORS, signed conversation ids, rate limits, text-only rendering) and the Chromium tests at 1280 and 360 pixels are in [docs/chat-widget.md](docs/chat-widget.md)
- **MCP server.** Five tools over the lead desk and the Zoho client, on the official `mcp` SDK over stdio. Strict schemas, credentials from the environment only, every write takes `confirm` and an idempotency key. [docs/zoho-mcp.md](docs/zoho-mcp.md)
- **Zia Agents client.** A small client and stand-in, built from the saved pages. Nothing else is guessed. With the `ZIA_*` variables set, the MCP server offers it as a sixth tool, `zia_ask_agent`. It has not run against a live Zia agent.

```
./.venv/Scripts/python.exe -m pytest tests/test_widget_browser.py tests/test_mcp_stdio.py -q   # Chromium and a child process
./.venv/Scripts/python.exe demo_widget.py                                                      # the two demo sites on :8101 and :8102
```

**Scope and next steps.** Tested against stand-in Zoho and Zia servers and the two demo sites. The limits are in [docs/chat-widget.md](docs/chat-widget.md).

## WhatsApp, Discord and Notion lanes: a customer message in, a staff ticket out

A WhatsApp message reaches the agent and the reply goes back. An escalated turn posts one staff message in Discord with Take and Resolve buttons and one row in a Notion ticket log, and a click moves the row's status. Each answers a retried delivery once and keeps customer words and contact details out of logs and the staff channel. [WhatsApp](docs/whatsapp-lane.md), [Discord](docs/discord-handoff.md), [Notion](docs/notion-log.md)

```
./.venv/Scripts/python.exe -m pytest tests/test_whatsapp_lane.py tests/test_discord_handoff.py tests/test_notion_log.py -q   # 223 tests, 120 seeded random worlds
./.venv/Scripts/python.exe tests/mutation_check.py Notion                                                                   # 14 mutants (WhatsApp 17, Discord 19), all caught
```

`serve.py` turns these on from the environment: every escalation from any front (HTTP, widget, WhatsApp, Gorgias) opens the ticket, button clicks arrive at `/discord/interactions` and Meta's webhook at `/whatsapp/webhook`.

**Scope and next steps.** The Notion log ran live through the server: a repeated escalation made one row and a signed click moved it to Taken ([record](docs/test-runs/2026-12-30-live-lanes.txt)). Discord and WhatsApp are tested against stand-ins written from the saved vendor pages: no Discord server or Meta business number is connected.

## Zendesk lane: a signed ticket webhook in, a private draft or a public reply out, under a daily spend cap (tested against a stand-in Zendesk)

The answer goes back as a private note, or as a public reply in `auto` mode for allowed intents only. A tag per answered comment keeps a repeated delivery from answering twice, and model spend is counted against a daily cap. A graded set of 26 labelled tickets runs the whole lane. [Zendesk lane](docs/zendesk-lane.md)

```
./.venv/Scripts/python.exe -m pytest tests/test_zendesk_lane.py tests/test_zendesk_graded.py -q   # 167 tests, 120 seeded random worlds
./.venv/Scripts/python.exe tests/mutation_check.py Zendesk                                      # 26 mutants, all caught
./.venv/Scripts/python.exe eval_zendesk_graded.py --live                                        # 26 tickets, a real model: 26 of 26 on the recorded run
```

## Gorgias lane: a drafted answer as an internal note on every waiting ticket

`python -m agent.gorgias_lane` reads the open tickets, runs the agent on each customer message that nothing has answered, and writes the answer as an internal note a person checks and sends. A note names the message it answers, so a second run adds nothing. The client under it waits out a rate limit and never repeats a write that may have landed. It ran on a Gorgias trial helpdesk against the development store: 3 notes on the first run, none on the second ([record](docs/test-runs/2026-12-30-live-lanes.txt)).

```powershell
./.venv/Scripts/python.exe -m pytest tests/test_gorgias.py tests/test_gorgias_lane.py -q   # 290 tests, 270 of them seeded random fault runs
```

## Re:amaze brand to brand migration: every conversation and message copied through the API, safe to run again, then read back and checked (tested against a stand-in Re:amaze)

Two Re:amaze brands are two hosts (https://{brand}.reamaze.io/api/v1), so a merge reads one brand and writes the other. python -m agent.reamaze plan reads both brands and writes nothing: it lists every conversation, message and status, and stops on a channel the target brand does not have. un copies each conversation with its tags, status, sender and internal notes, with notifications, auto resolve and surveys switched off on every write, so the migration sends no email and every status stays as it was copied. Each copy carries a marker tag and each message an origin_id, so a second run, or a run after a crash, finds its own work and writes nothing twice. erify reads the target back and names any conversation that is missing, doubled, in the wrong channel or brand, or different in text, order, sender, visibility or attachments. [Re:amaze migration](docs/reamaze-migration.md)

```
./.venv/Scripts/python.exe -m pytest tests/test_reamaze_migrate.py -q                     # 95 tests, 60 seeded random worlds with faults and a crash
./.venv/Scripts/python.exe tests/mutation_check.py Reamaze                                # 27 mutants, all caught
```

**Scope and next steps.** Built and tested against a stand-in written from the saved Re:amaze API pages (docs/vendor-contract/reamaze-*.txt). Not run against a live Re:amaze account. The pages document no created_at on a write, so a copied message carries the migration time (--date-footer keeps the original time in the text). The limits are in [docs/reamaze-migration.md](docs/reamaze-migration.md).

## Appointment booking on Google Calendar (tested against a stand-in, run once for real)

The agent offers the next three free times, takes a pick and a name, and books one event. It reads free/busy again before the write, looks an event up after a lost answer instead of sending it twice, and never treats an unreadable calendar as free. [Details](docs/gcal-booking.md)

```
./.venv/Scripts/python.exe -m pytest tests/test_gcal_booking.py -q   # 124 tests, 40 seeded random worlds
./.venv/Scripts/python.exe tests/mutation_check.py GCal               # 54 mutants, all caught
```

**Scope and next steps.** Tested against a stand-in, and run once for real on a temporary calendar that was deleted afterwards ([record](docs/test-runs/2026-11-14-gcal-real-run.txt)). The OAuth exchange is the caller's. Not wired into `serve.py`.

## Claude API, watsonx.ai and xAI Grok providers (tested against stand-ins)

`LLM_PROVIDER=anthropic` answers with Anthropic's Claude API (`claude-sonnet-5-5`), `watsonx` with IBM watsonx.ai and `xai` with xAI's Grok (`grok-4.7`) instead of Groq, which stays the default. One switch moves every path, so the grounding guard and the escalation floor judge any provider's reply as they judge a Groq one.

All three are plain HTTP clients with no vendor SDK. Each failure is a named error that ends in a person, and the key is kept out of every message. **Written from each vendor's documentation and tested against stand-in servers I wrote from the saved pages. The watsonx.ai and xAI providers take a live key in `WATSONX_API_KEY` and `XAI_API_KEY`.** Open items: [Claude](docs/claude-api-provider.md), [watsonx](docs/watsonx.md), [xAI Grok](docs/xai-grok.md) (also covers `agent/xai_imagine.py`, a Grok Imagine client not wired into the agent).

```
LLM_PROVIDER=xai XAI_API_KEY=... ./.venv/Scripts/python.exe -m uvicorn serve:app --port 8008   # or anthropic with ANTHROPIC_API_KEY, or watsonx with WATSONX_API_KEY and WATSONX_PROJECT_ID
./.venv/Scripts/python.exe -m pytest tests/test_anthropic_llm.py tests/test_anthropic_chat_path.py -q   # 142 tests against the Claude stand-in
./.venv/Scripts/python.exe -m pytest tests/test_watsonx_llm.py tests/test_watsonx_chat_path.py -q      # 211 tests against the IBM stand-in
./.venv/Scripts/python.exe -m pytest tests/test_xai_llm.py tests/test_xai_chat_path.py tests/test_xai_imagine.py -q   # 437 tests against the xAI stand-in
./.venv/Scripts/python.exe tests/mutation_check.py "Claude API"                                         # 74 mutants for the Claude provider
./.venv/Scripts/python.exe tests/mutation_check.py "watsonx"                                            # 120 mutants for the watsonx provider
./.venv/Scripts/python.exe tests/mutation_check.py xAI                                                  # 158 mutants for the xAI code
```

## WhatsApp brain: ask ChatGPT or Claude about your WhatsApp groups, read only (tested against a stand-in WAHA)

Ask what you missed today, who is waiting on you, which tasks are open and who owns them, what someone said about a project last week, and what needs your attention, about your own WhatsApp group chats. WAHA (the WEBJS engine) posts the messages of the WhatsApp groups you approve to a receiver. The receiver keeps them in PostgreSQL 17, and an MCP server answers for Claude over stdio and for a ChatGPT connector over streamable HTTP with a bearer token. Code in `whatsapp-brain/`, design and the source of each shape in [docs/whatsapp-brain.md](docs/whatsapp-brain.md), risks and costs in [docs/whatsapp-limits.md](docs/whatsapp-limits.md).

- **Read only.** No tool sends, edits or deletes, and no code path calls a WAHA send endpoint. The MCP server connects as a Postgres role that can only `select`, in read only transactions. A test scans the source for any other outgoing call.
- **Approved chats only.** A message from a chat that is not on the approved list is dropped and counted before it reaches the database. The read side joins against the approved list too.
- **Disconnect and back-fill.** A session that is not WORKING opens a gap and every answer starts with `DATA STALE` until it closes. On reconnect the receiver reads the gap back from WAHA and stores nothing twice. A WAHA killed without a status event is noticed by a read only probe.
- **PostgreSQL full text search.** `search_project` queries a stored `tsvector` column with a GIN index. Every answer cites each message as `[time | chat | sender]`.
- **MCP server for Claude and a ChatGPT connector.** Seven tools: the five questions, plus the `search` and `fetch` pair the saved OpenAI pages ask a ChatGPT connector for. Driven by the official `mcp` client in process, over stdio and over HTTP with a bearer token.

```
docker run -d --name wabrain-pg -e POSTGRES_PASSWORD=localsuper -e POSTGRES_DB=wabrain -p 54941:5432 postgres:17
./.venv/Scripts/python.exe -m pytest whatsapp-brain/tests -q           # 136 tests, 300 seeded random worlds (its own command: the conftest.py files collide)
./.venv/Scripts/python.exe whatsapp-brain/tests/mutation_check.py      # 32 mutants: each guard broken on purpose
./.venv/Scripts/python.exe whatsapp-brain/demo_run.py                  # kill the stand-in, send while it is down, reconnect, ask again
```

- **Tests:** 136 tests pass in 300 seconds, including 300 seeded random worlds with repeated deliveries, out of order events, unapproved chats and a disconnect in the middle: 17,448 delivered events, 8,259 duplicate deliveries absorbed, 3,883 unapproved deliveries dropped, 6,389 approved messages checked field by field against a small oracle, 2,750 recovered by back-fill ([run](docs/test-runs/2026-12-15-whatsapp-brain-tests.txt)).
- **Mutation check:** 32 mutants (the approved filter, idempotency, the stale flag, the back-fill window and paging, the read only role and setting, the HMAC check, the bearer check and more), all 32 turn the suite red ([run](docs/test-runs/2026-12-15-whatsapp-brain-mutation-check.txt)).
- **Demo run:** three messages from two approved groups and one from an unapproved group, kill the stand-in, two more messages while it is down, reconnect, ask again: 15 of 15 checks pass ([run](docs/test-runs/2026-12-15-whatsapp-brain-demo.txt)).
- **Claude Code:** one real `claude -p` run called `who_is_waiting_on_me` on the stdio server and quoted Maya Santos, the time and the data freshness ([run](docs/test-runs/2026-12-15-whatsapp-brain-claude-cli.txt)).

**Scope and next steps.** Built and tested against a stand-in WAHA written from the saved WAHA pages in `docs/vendor-contract/`. No real WhatsApp number was linked and no real group was read.

Limits:

- WAHA is an unofficial gateway and WhatsApp can restrict a number linked through it. The mitigations and what Meta's official Groups API does and does not cover are in [docs/whatsapp-limits.md](docs/whatsapp-limits.md).
- Waiting and task answers come from word rules, not understanding, so a request without a trigger word is missed.
- ChatGPT was not tried with an account. The saved OpenAI pages describe OAuth 2.1 for a protected connector and this server takes a static bearer token, so ChatGPT needs an OAuth layer in front of it.
- The back-fill asks WAHA only for the window after the last message the receiver heard, and a new database imports only the days set in `WABRAIN_INITIAL_DAYS` (default 0), so it does not depend on how much history WAHA keeps. Edits and deletions are not tracked.

## The support console (login, roles, many stores)

A web console around the same engine. A team can use it, and a new store is a new row rather than a new build. `console_api/` (FastAPI) holds the rules. `console_web/` (Next.js App Router, Tailwind and MUI) is the screen.

Sign in with email and password as an **admin** (everything for a store, the audit log, the policy editor) or an **agent** (inbox, handoffs, live chat, lookup). One person can belong to several stores. Tenant isolation is Postgres row level security, enabled and forced. The API connects as a role that cannot bypass it. Roles, pages, login rules, the demo logins and how to point it at another store are in [docs/support-console.md](docs/support-console.md).

```
docker run -d --name support-console-pg -e POSTGRES_PASSWORD=localsuper -e POSTGRES_DB=console -p 54931:5432 postgres:17
./.venv/Scripts/python.exe -m console_api.migrate --reset        # schema, roles, forced RLS
./.venv/Scripts/python.exe -m console_api.seed                   # demo stores, two logins, a week of conversations
CONSOLE_ALLOWED_ORIGINS=http://localhost:3100 ./.venv/Scripts/python.exe -m uvicorn console_api.main:app --port 8010
cd console_web && npm install && npx next dev --port 3100        # then open http://localhost:3100
```

```
./.venv/Scripts/python.exe -m pytest tests_console -q             # 72 tests: isolation, roles, login, the API, customer memory, opt-out and reply rules
./.venv/Scripts/python.exe tests_console/mutation_check.py        # 25 mutants: each database rule broken on purpose
cd console_web && node tests/e2e.js                               # 37 browser checks at 1280 and 390, both roles
```

Run the engine and console suites as two commands, not one. Two `conftest.py` files collide. The mutation harness rebuilds the local `console` database. Reseed afterwards and run it only against that local database.

## Scope and next steps

- The console runs locally, and its session lockout counters are in memory (one process).
- The guard checks figures, a list of commitment phrases and unsupported outcomes, so other wording claims rely on the prompt and on human review of escalations. Policy retrieval is word overlap over a handful of sections, and out-of-scope messages are escalated.
- Zoho CRM is the one CRM, and Zendesk the one helpdesk, each tested against a stand-in server.
- **Memory.** API and agent only; a console screen is next. It costs one extra model call per answered turn ([docs/customer-memory.md](docs/customer-memory.md)).

## Run it

```
python -m venv .venv && ./.venv/Scripts/python.exe -m pip install -r requirements.txt
# keys: GROQ_API_KEY, SHOPIFY_SHOP, SHOPIFY_ACCESS_TOKEN in the environment (or the saved secret files, see agent/config.py)
# for Claude, watsonx.ai or xAI Grok instead of Groq: LLM_PROVIDER and that provider's key, see the providers section
./.venv/Scripts/python.exe seed_fulfillment.py              # marks one dev-store order shipped with tracking
SUPPORT_AGENT_KEY=demo-key ./.venv/Scripts/python.exe -m uvicorn serve:app --port 8008
```
