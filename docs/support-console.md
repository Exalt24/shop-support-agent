# The support console

*Roles, isolation, login, the demo logins and how to reuse the console for another store. The README keeps the summary and the commands.*

- **Roles and stores.** Sign in with email and password. An **admin** sees everything for a store, plus the audit log and the policy editor. An **agent** sees the inbox, handoffs, live chat and lookup. One person can belong to several stores and switch between them. A store you do not belong to answers 404, never 403, so its existence is not confirmed.
- **Pages.** Dashboard, a three-pane inbox (list, thread, order and agent steps), a handoff queue with one owner per case (claim, reply, resolve), a live chat that talks to the real agent as a customer (on an insurance store, as a lead, with STOP and START to try), order and product lookup, an admin audit log (built with MUI: filter chips, a table with a sticky header and a pager, in the same App Router layout as the Tailwind pages), a policy editor and, beside it, the store's reply rules (`shop` or `insurance`, admin only, audited). An opted-out contact is marked on the thread and cannot be sent a reply, only closed. Every status is an icon plus a word. It works at phone width.
- **Isolation lives in the database.** One Postgres database, a `tenant_id` on every tenant table, row level security enabled and forced. The API connects as `console_app`, which is not a superuser, does not bypass row security and does not own the tables; startup refuses to serve otherwise. The tenant is bound per transaction. The audit log is append-only and admin-readable. The Shopify token is stored encrypted and is never sent to the browser.
- **Login.** bcrypt, a signed session cookie (httponly, SameSite=Lax), a lockout after five failures per ten minutes per email and address, and a CSRF guard on writes.

Demo logins (local only, written in `console_api/seed.py`): `admin@demo.test` / `demo-admin-pass` (all three: two shops and the insurance lead desk), `agent@demo.test` / `demo-agent-pass` (one store).

**Before any real use:** `python -m console_api.seed --purge` removes every demo row, then set real passwords and connect a real store. The seed passwords are public (here and in `console_api/seed.py`) on purpose and must never reach a live database.

**Reusing it for another store:** insert a `tenants` row (slug, name, shop domain, encrypted token via `console_api/secrets_store.py`, policy markdown, and `rules` if it is not a shop) and a `memberships` row per person. The engine reads that store's orders and policy; nothing else changes. A different shop platform means swapping `agent/shopify.py`, not the console.

## The MUI audit screen and its check

`console_web/src/components/mui/AuditView.tsx` renders the audit log with MUI (`@mui/material` 7, `@mui/material-nextjs` for the App Router style cache, `enableCssLayer` so MUI sits in its own cascade layer beside Tailwind). `npm run build && npm run test:ssr` starts a stand-in for the console API, starts the built console against it and reads the server-rendered HTML: the rows, the plain-language labels, the filter and pager links, the empty state, the redirect without a session, and that the MUI styles arrive in the first response. It does not take screenshots: the existing `tests/e2e.js` drives the page in a browser at 1280 pixels.
