"""Break each guard in whatsapp-brain on purpose and prove the suite goes red. A guard whose removal changes nothing is decoration.

Every mutant is applied to the real source, the suite is run (stopping at the first red test), and the file is restored byte for byte, which
is checked and not assumed. A mutant that leaves the suite green SURVIVES, and that fails this run. A mutant that hangs the suite counts as
caught but is reported as HUNG, because it is a different failure.

    python whatsapp-brain/tests/mutation_check.py            # all mutants
    python whatsapp-brain/tests/mutation_check.py 0:10       # a slice, for a long run in chunks
    python whatsapp-brain/tests/mutation_check.py --list

The suite needs the Postgres from tests/conftest.py. The random-world test runs 40 worlds here (WABRAIN_WORLDS) to keep a run short; the
full 300 run on every ordinary test run.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent                                     # whatsapp-brain/
PKG = ROOT / "wabrain"
FILES = ["test_ingest.py", "test_read_only.py", "test_brain.py", "test_contract.py", "test_mcp.py", "test_watchdog.py", "test_disconnect.py",
         "test_random_worlds.py"]

MUTANTS = [
    # (file, original, replacement, what removing the guard would let through)
    ("ingest.py", "if chat not in self.approved:", "if False:", "a message from an unapproved chat is stored"),
    ("ingest.py", "self.counters[\"dropped_unapproved\"] += 1", "self.counters[\"dropped_unapproved\"] += 0", "the dropped counter no longer proves anything was dropped"),
    ("ingest.py", "on conflict (msg_id) do nothing returning msg_id", "on conflict (msg_id) do update set body = excluded.body returning msg_id",
     "a repeated delivery rewrites the stored message"),
    ("ingest.py", "return payload.get(\"participant\") or None", "return payload.get(\"from\")", "every group message is attributed to the group, not the sender"),
    ("ingest.py", "name = data.get(\"notifyName\")", "name = data.get(\"pushName\")", "the sender's display name is lost"),
    ("ingest.py", "sent_at = datetime.fromtimestamp(float(ts), tz=timezone.utc)", "sent_at = datetime.fromtimestamp(float(ts) + 28800, tz=timezone.utc)",
     "the owner's time zone is baked into stored times"),
    ("ingest.py", "                if status != \"WORKING\":\n                    c.execute(\"insert into gaps", "                if False:\n                    c.execute(\"insert into gaps",
     "a FAILED or STOPPED session opens no gap, so nothing is back-filled and nothing is marked stale"),
    ("ingest.py", "gap_start = min(at, prev[\"last_event_at\"]) if", "gap_start = at if", "a hard kill leaves the gap starting after the missed messages"),
    ("ingest.py", "if prev is not None and prev[\"status_at\"] > at:", "if False:", "a late older status event overwrites a newer one"),
    ("backfill.py", "- timedelta(seconds=self.overlap_seconds)", "+ timedelta(seconds=self.overlap_seconds)", "the back-fill window starts after the gap, losing the edge"),
    ("backfill.py", "offset += self.page_limit\n", "offset += self.page_limit + 1\n", "the back-fill skips a message at every page boundary"),
    ("backfill.py", "if len(page) < self.page_limit:", "if True:", "the back-fill reads only the first page"),
    ("backfill.py", "and (backfill_started_at is null or last_error is not null)", "and backfill_started_at is null",
     "a back-fill that failed is never retried and the data stays stale forever"),
    ("backfill.py", "update gaps set last_error = %s where id = %s", "update gaps set backfilled_at = now(), last_error = %s where id = %s",
     "a failed back-fill closes the gap and the data is reported current"),
    ("brain.py", "        if gap:\n            why =", "        if False:\n            why =", "data is reported current while a gap is still open"),
    ("brain.py", "        elif status != \"WORKING\":", "        elif False:", "data is reported current while the session is FAILED or STOPPED"),
    ("brain.py", "from messages m join approved_chats c on c.chat_id = m.chat_id \"\n            \"where m.sent_at", "from messages m left join approved_chats c on c.chat_id = m.chat_id \"\n            \"where m.sent_at",
     "a row from an unapproved chat is shown if one gets into the table"),
    ("brain.py", "if m.chat_id in last_reply and last_reply[m.chat_id] > m.sent_at:", "if False:", "a question the owner already answered is still listed as waiting"),
    ("brain.py", "return dt.astimezone(self.tz).strftime", "return dt.strftime", "times are shown in UTC but labelled as the owner's zone"),
    ("brain.py", "theirs = sorted((m for m in msgs if not self._is_owner(m, ids))", "theirs = sorted((m for m in msgs if True)", "the owner's own messages are listed as missed"),
    ("brain.py", "who = m.sender_name or m.sender_id or \"unknown sender\"", "who = \"someone\"", "a cited message no longer names its sender"),
    ("brain.py", "where m.tsv @@ q and m.sent_at >= %s", "where m.sent_at >= %s", "search returns every message whatever the term"),
    ("rules.py", "REQUEST_PHRASES = (\"please\",", "REQUEST_PHRASES = (\"pleasex\",", "a polite request is no longer a request"),
    ("db.py", "options.append(\"-c default_transaction_read_only=on\")", "options.append(\"-c application_name=wabrain\")", "the read side can write if its role ever can"),
    ("db.py", "grant select on all tables in schema {} to {}", "grant all on all tables in schema {} to {}", "the read role can write"),
    ("watchdog.py", "        except BackfillError:\n            seen = UNREACHABLE", "        except BackfillError:\n            seen = \"WORKING\"",
     "a killed WAHA that sends no status event is never noticed and answers stay current"),
    ("watchdog.py", "        if gap is not None:\n            self.backfiller.run(gap)", "        if False:\n            self.backfiller.run(gap)",
     "the probe sees WAHA come back but never back-fills the gap"),
    ("webhook.py", "return bool(header) and hmac.compare_digest(sign(key, body), header.strip().lower())", "return True", "a forged webhook is accepted"),
    ("webhook.py", "hashlib.sha512", "hashlib.sha256", "the signature check uses the wrong algorithm"),
    ("mcp_server.py", "if scheme.lower() != b\"bearer\" or not hmac.compare_digest(supplied.strip(), self.token):", "if scheme.lower() != b\"bearer\":",
     "any bearer token opens the HTTP server"),
    ("mcp_server.py", "if scheme.lower() != b\"bearer\" or not hmac.compare_digest(supplied.strip(), self.token):", "if not hmac.compare_digest(supplied.strip(), self.token):",
     "a Basic or bare token is accepted as a bearer token"),
    ("mcp_server.py", "READ_ONLY = types.ToolAnnotations(readOnlyHint=True,", "READ_ONLY = types.ToolAnnotations(readOnlyHint=False,", "the tools stop declaring themselves read only"),
]


def run_suite(env: dict) -> tuple[int, str]:
    args = [sys.executable, "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider", *[str(HERE / f) for f in FILES]]
    try:
        p = subprocess.run(args, cwd=ROOT.parent, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=1200)
    except subprocess.TimeoutExpired:
        return -9, "HUNG"
    out = p.stdout + p.stderr
    failed = [ln for ln in out.splitlines() if ln.startswith("FAILED") or ln.startswith("ERROR")]
    return p.returncode, (failed[0][:140] if failed else out.strip().splitlines()[-1] if out.strip() else "")


def main(argv: list[str]) -> int:
    if "--list" in argv:
        for i, (f, o, r, why) in enumerate(MUTANTS):
            print("%2d  %-14s %s" % (i, f, why))
        return 0
    lo, hi = 0, len(MUTANTS)
    for a in argv:
        if ":" in a:
            x, y = a.split(":")
            lo, hi = int(x or 0), int(y or len(MUTANTS))
    env = {**os.environ, "WABRAIN_WORLDS": "40", "PYTHONDONTWRITEBYTECODE": "1"}
    if "--baseline" in argv:
        code, note = run_suite(env)
        print("baseline: %s (%s)" % ("green" if code == 0 else "RED", note))
        if code != 0:
            return 1
    caught = survived = hung = 0
    started = time.time()
    for i in range(lo, hi):
        fname, original, replacement, why = MUTANTS[i]
        path = PKG / fname
        before = path.read_bytes()
        text = before.decode("utf-8")
        if text.count(original) != 1:
            print("%2d  BAD MUTANT %s: the original text appears %d times" % (i, fname, text.count(original)))
            return 2
        try:
            path.write_bytes(text.replace(original, replacement).encode("utf-8"))
            code, note = run_suite(env)
        finally:
            path.write_bytes(before)
        if path.read_bytes() != before:
            print("%2d  RESTORE FAILED for %s" % (i, fname))
            return 2
        if code == -9:
            hung += 1
            print("%2d  HUNG     %-14s %s" % (i, fname, why))
        elif code != 0:
            caught += 1
            print("%2d  CAUGHT   %-14s %s  <- %s" % (i, fname, why, note))
        else:
            survived += 1
            print("%2d  SURVIVED %-14s %s" % (i, fname, why))
    total = hi - lo
    print("mutants: %d, caught %d, hung %d, survived %d, in %.0f s" % (total, caught + hung, hung, survived, time.time() - started))
    return 1 if survived else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
