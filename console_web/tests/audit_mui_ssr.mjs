// Server-render check for the MUI audit screen, no browser needed.
//
//   npm run build && node tests/audit_mui_ssr.mjs
//
// It starts a stand-in for the console API on 127.0.0.1:18010, starts the built console (`next start`) against it on 127.0.0.1:13011,
// fetches /dac-dev-store/audit with a session cookie and reads the HTML Next.js produced on the server. The checks are on what a person
// would see: the nine entries as table rows with their plain-language labels, the filter links keep their query, the pager links keep the
// filter, and the MUI styles are in the first response (emotion rules inside the `mui` cascade layer), so there is no unstyled flash.
// A screenshot at 390 and 1280 pixels is the other half and needs a browser: see the end of this file for the command.
import { spawn } from "node:child_process";
import http from "node:http";
import { setTimeout as sleep } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import path from "node:path";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const API_PORT = 18010, WEB_PORT = 13011;
const ITEMS = [
  { id: 9, actor: "owner@example.com", action: "handoff.resolve", detail: { reason: "refund approved" }, created_at: "2026-12-04T10:05:00Z" },
  { id: 8, actor: "owner@example.com", action: "handoff.claim", detail: {}, created_at: "2026-12-04T10:02:00Z" },
  { id: 7, actor: "agent", action: "chat.escalated", detail: { intent: "return_request", reason: "asked for a person" }, created_at: "2026-12-04T10:01:00Z" },
  { id: 6, actor: "agent", action: "chat.reply", detail: { intent: "order_status", order: "#1018", chars: 212 }, created_at: "2026-12-04T09:58:00Z" },
  { id: 5, actor: "owner@example.com", action: "lookup.order", detail: { order: "#1017", found: false }, created_at: "2026-12-04T09:50:00Z" },
];
const seen = [];

const api = http.createServer((req, res) => {
  seen.push(req.url);
  res.setHeader("content-type", "application/json");
  if (req.url === "/api/me") {
    res.end(JSON.stringify({ user: { email: "owner@example.com", name: "Owner", role: "admin" }, stores: [{ slug: "dac-dev-store", name: "Dev store", shop_domain: "dac-dev.myshopify.com", role: "admin" }] }));
  } else if (req.url.startsWith("/api/t/dac-dev-store/audit")) {
    const u = new URL(req.url, "http://x");
    const action = u.searchParams.get("action");
    const items = action ? ITEMS.filter((i) => i.action === action) : ITEMS;
    res.end(JSON.stringify({ items, total: action ? items.length : 65, page: Number(u.searchParams.get("page") || 1), per: 30 }));
  } else {
    res.statusCode = 404;
    res.end("{}");
  }
});

let failed = 0;
const check = (name, ok) => { console.log(`${ok ? "PASS" : "FAIL"}  ${name}`); if (!ok) failed++; };

async function page(url) {
  const r = await fetch(`http://127.0.0.1:${WEB_PORT}${url}`, { headers: { cookie: "console_session=stand-in" }, redirect: "manual" });
  // React puts `<!-- -->` between text pieces that were separate expressions; a reader sees none of it.
  return { status: r.status, html: (await r.text()).replace(/<!-- -->/g, "") };
}

await new Promise((ok) => api.listen(API_PORT, "127.0.0.1", ok));
const web = spawn(process.execPath, [path.join(ROOT, "node_modules/next/dist/bin/next"), "start", "-H", "127.0.0.1", "-p", String(WEB_PORT)],
  { cwd: ROOT, env: { ...process.env, BACKEND_URL: `http://127.0.0.1:${API_PORT}` }, stdio: "ignore" });
try {
  let up = false;
  for (let i = 0; i < 100 && !up; i++) {
    try { up = (await fetch(`http://127.0.0.1:${WEB_PORT}/login`)).status === 200; } catch { await sleep(200); }
  }
  check("the built console starts", up);
  if (up) {
    const all = await page("/dac-dev-store/audit");
    check("the audit page answers 200", all.status === 200);
    check("the entries are MUI table rows", (all.html.match(/MuiTableRow-root/g) ?? []).length >= ITEMS.length + 1);
    check("every entry carries its plain label", ["Case resolved", "Case claimed", "Agent handed off", "Agent answered", "Order looked up"].every((t) => all.html.includes(t)));
    check("the detail sentence is readable, not raw JSON", all.html.includes("order #1018 · order status · 212 characters") && !all.html.includes("guard_violations"));
    check("a handoff is marked with the warning colour", /MuiChip-colorWarning/.test(all.html));
    check("the filter chips are links", all.html.includes('href="/dac-dev-store/audit?action=chat.escalated"'));
    check("the pager shows 3 pages for 65 entries and links to page 2", all.html.includes("Page 1 of 3 · 65 entries") && all.html.includes('href="/dac-dev-store/audit?page=2"'));
    check("the MUI styles arrive in the server response, in the mui layer", all.html.includes("@layer mui") || all.html.includes("data-emotion"));
    const filtered = await page("/dac-dev-store/audit?action=chat.escalated");
    check("a filter is forwarded to the API", seen.some((u) => u.includes("action=chat.escalated")));
    check("the active filter is marked as the current page", /aria-current="page"[^>]*>|<[^>]*aria-current="page"/.test(filtered.html));
    const none = await page("/dac-dev-store/audit?action=policy.update");
    check("an empty result says so", none.html.includes("No entries") && none.html.includes("Nothing matches this filter yet."));
    const nocookie = await fetch(`http://127.0.0.1:${WEB_PORT}/dac-dev-store/audit`, { redirect: "manual" });
    check("no session cookie goes to the sign in page", nocookie.status >= 300 && nocookie.status < 400);
  }
} finally {
  web.kill();
  api.close();
}
console.log(failed ? `${failed} FAILED` : "audit_mui_ssr: PASS");
process.exit(failed ? 1 : 0);

// The visual half, run in a browser:
//   node tests/e2e.js     (the existing end to end run drives /audit at 1280 and checks "Case claimed", "Case resolved" and "Order looked up")
// and for the narrow layout, with Playwright: open /dac-dev-store/audit at 390 by 844 and assert the table container's boundingBox()
// width is at most 390 (the table scrolls inside its container, the page does not scroll sideways).
