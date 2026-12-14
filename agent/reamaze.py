"""Re:amaze brand to brand migration: copy every conversation and message of one brand into another through the REST API, safe to run
again, then read both sides back and say what does not match.

Written against the pages saved in docs/vendor-contract/reamaze-*.txt. Never run against a live Re:amaze account: the tests use the stand-in
in agent/reamaze_fake.py. Each rule names its source.

  Brand scope (reamaze-api-introduction.txt): "API Requests are scoped by Brand, which is identified by the host of the API end point", so a
    source and a target are two hosts, https://{brand}.reamaze.io/api/v1/... Auth is HTTP Basic with the login email and the API token, and
    the request must send Accept: application/json.
  Rate limit (same page): "will respond with a HTTP 429 Too Many Requests response code when the limit is reached". The page gives no
    Retry-After header, so a 429 waits the header when there is one and otherwise backs off.
  Reading (reamaze-get-conversations.txt, reamaze-get-messages.txt): lists carry page_size, page_count and total_count; "By default, this API
    end point only returns unarchived conversations", so every read here passes filter=all. Messages come "sorted by created_at in descending
    order", so they are put back in order before they are written.
  Writing (reamaze-post-conversations.txt, reamaze-post-messages.txt): category is the slug of a Channel, tag_list and status can be set at
    creation, a message takes visibility 0 (regular) or 1 (internal note), user {name, email} names the sender, origin_id "will help
    prevent duplicates", and suppress_notifications, suppress_autoresolve and suppress_surveys stop Re:amaze from emailing customers, marking
    the conversation Done after a staff message, and sending a survey. All three are set on every write, because a migration must never
    send a customer anything and must not change a status.
  Channels (reamaze-get-channels.txt): each channel names its brand, which is how "appears under the correct brand" is checked.
  Dates: the pages document no created_at on a POST, so a migrated message carries the migration time. `date_footer` appends the original
    time to the body when the owner wants it kept in the text; the source's own times are in the report either way.

What it never does: write before the whole plan is clean (an unmapped channel stops the run with nothing written), email anyone, copy a
conversation twice (each target conversation carries a marker tag, each message an origin_id derived from its place), or call a copy
verified without reading it back.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from .zoho_crm import HttpxTransport, Transport, TransportError

PAGE_SIZE = 30
MAX_PAGES = 2000
MAX_RETRY_WAIT = 60.0
RETRY_STATUSES = (429, 500, 502, 503, 504)
COPIED_VISIBILITY = (0, 1)           # 2 is a "Collision Detected Message": a system line, not part of the conversation
QUIET = {"suppress_notifications": True, "suppress_autoresolve": True, "suppress_surveys": True}


class ReamazeError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class MigrationRefused(RuntimeError):
    """The plan has problems, so nothing was written."""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


def auth_header(email: str, token: str) -> str:
    return "Basic " + base64.b64encode(f"{email}:{token}".encode("utf-8")).decode("ascii")


# ---- the client -------------------------------------------------------------------------------------------------------

class ReamazeClient:
    def __init__(self, brand: str, email: str, token: str, http: Transport | None = None, *, base: str | None = None,
                 sleep: Callable[[float], None] = time.sleep, max_attempts: int = 4):
        self.brand = brand
        self._base = (base or f"https://{brand}.reamaze.io").rstrip("/") + "/api/v1"
        self._auth = auth_header(email, token)
        self._http, self._sleep, self._max = http or HttpxTransport(), sleep, max_attempts

    def _headers(self) -> dict:
        return {"Authorization": self._auth, "Accept": "application/json", "Content-Type": "application/json"}

    @staticmethod
    def _retry_after(r, fallback: float) -> float:
        try:
            return max(0.0, float((getattr(r, "headers", None) or {}).get("Retry-After")))
        except (TypeError, ValueError):
            return fallback

    def _call(self, method: str, path: str, *, body: Any = None, params: Mapping[str, str] | None = None,
              recheck: Callable[[], Any] | None = None) -> Any:
        """One request with retries. A timeout or a 5xx does not say whether a write was applied, so before every retry of a write
        `recheck` looks for the result; when it finds one the write is not repeated and that result is returned."""
        wait = 0.5
        for attempt in range(1, self._max + 1):
            if attempt > 1 and recheck is not None:
                found = recheck()
                if found is not None:
                    return found
            try:
                r = self._http.request(method, f"{self._base}{path}", headers=self._headers(), params=params, body=body)
            except TransportError:
                r = None
            if r is not None and r.status_code in (200, 201):
                try:
                    return r.json()
                except ValueError as e:
                    raise ReamazeError("unreadable answer from Re:amaze", r.status_code) from e
            if r is not None and r.status_code in RETRY_STATUSES:
                if attempt < self._max:
                    self._sleep(min(self._retry_after(r, wait), MAX_RETRY_WAIT))
                    wait *= 2
                continue
            if r is not None:
                raise ReamazeError(self._why(r), r.status_code)           # 401, 403, 404, 422: a retry cannot fix it
            if attempt < self._max:
                self._sleep(wait)
                wait *= 2
        raise ReamazeError(f"{method} {path} failed after {self._max} attempts", None)

    @staticmethod
    def _why(r) -> str:
        try:
            data = r.json()
        except (ValueError, AttributeError):
            data = None
        detail = json.dumps(data)[:200] if data else "no detail"
        return f"HTTP {r.status_code}: {detail}"

    def _all(self, path: str, key: str, params: Mapping[str, str]) -> list[dict]:
        """Every page of a list, and a refusal when what came back is not what total_count promised."""
        out: list[dict] = []
        page = 1
        while True:
            data = self._call("GET", path, params={**params, "page": str(page)})
            out.extend(data.get(key) or [])
            if page >= int(data.get("page_count") or 1):
                break
            page += 1
            if page > MAX_PAGES:
                raise ReamazeError(f"{path} has more than {MAX_PAGES} pages")
        total = data.get("total_count")
        if total is not None and int(total) != len(out):
            raise ReamazeError(f"{path} returned {len(out)} {key} but total_count says {total}: it changed while it was read")
        return out

    # reads
    def channels(self) -> list[dict]:
        return self._call("GET", "/channels").get("channels") or []

    def conversations(self, **params: str) -> list[dict]:
        return self._all("/conversations", "conversations", {"filter": "all", **params})

    def conversation(self, slug: str) -> dict:
        return self._call("GET", f"/conversations/{slug}")

    def messages(self, slug: str) -> list[dict]:
        """Oldest first. The API answers newest first, so the list is reversed and then ordered by time (ties keep their place)."""
        newest_first = self._all(f"/conversations/{slug}/messages", "messages", {})
        return sorted(reversed(newest_first), key=lambda m: m.get("created_at") or "")

    def find_by_tag(self, tag: str) -> list[dict]:
        return self.conversations(tag=tag)

    # writes
    def create_conversation(self, conversation: dict, recheck: Callable[[], Any] | None = None) -> dict:
        return self._call("POST", "/conversations", body={"conversation": conversation}, recheck=recheck)

    def add_message(self, slug: str, message: dict, recheck: Callable[[], Any] | None = None) -> dict:
        return self._call("POST", f"/conversations/{slug}/messages", body={"message": message}, recheck=recheck)

    def update_conversation(self, slug: str, patch: dict) -> dict:
        return self._call("PUT", f"/conversations/{slug}", body={"conversation": patch})


# ---- what is copied ---------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Settings:
    channel_map: Mapping[str, str] = field(default_factory=dict)      # source channel slug -> target channel slug (same slug when absent)
    keep_assignee: bool = False                                       # the assignee must exist as staff in the target, so off by default
    date_footer: bool = False


@dataclass
class SourceConversation:
    slug: str
    subject: str
    status: int
    tags: list[str]
    author: dict
    category: str
    assignee: str | None
    messages: list[dict]                       # every message, oldest first
    kept: list[dict] = field(default_factory=list)


def marker(src_brand: str, slug: str) -> str:
    """The tag that says "this target conversation is the copy of that source conversation"; it is how a rerun finds its own work."""
    tag = f"mig_{src_brand}_{slug}".lower()
    tag = re.sub(r"[^a-z0-9_]+", "_", tag)
    return tag if len(tag) <= 60 else f"mig_{src_brand.lower()}_{hashlib.sha1(slug.encode()).hexdigest()[:12]}"


def origin_id(src_brand: str, slug: str, n: int) -> str:
    return f"mig:{src_brand}:{slug}:{n}"


def body_for(message: dict, date_footer: bool) -> str:
    body = message.get("body") or ""
    return f"{body}\n\n(Originally sent {message.get('created_at')})" if date_footer else body


def _user(message: dict) -> dict:
    u = message.get("user") or {}
    return {"name": u.get("name") or "", "email": u.get("email") or ""}


def _assignee_email(conv: dict) -> str | None:
    a = conv.get("assignee")
    return (a.get("email") if isinstance(a, dict) else a) or None


@dataclass
class Plan:
    conversations: list[SourceConversation]
    problems: list[str]
    skipped_messages: int = 0

    def summary(self) -> dict:
        by_status: dict[int, int] = {}
        for c in self.conversations:
            by_status[c.status] = by_status.get(c.status, 0) + 1
        return {"conversations": len(self.conversations), "messages": sum(len(c.kept) for c in self.conversations),
                "by_status": by_status, "skipped_collision_messages": self.skipped_messages, "problems": list(self.problems)}


def make_plan(src: ReamazeClient, dst: ReamazeClient, settings: Settings) -> Plan:
    """Reads both brands and writes nothing. Every problem found is listed, so one run shows all of them."""
    problems: list[str] = []
    dst_channels = dst.channels()
    dst_slugs = {c["slug"] for c in dst_channels}
    for c in dst_channels:
        url = (c.get("brand") or {}).get("url")
        if url and url != dst.brand:
            problems.append(f"channel {c['slug']} answered by the {dst.brand} host belongs to brand {url}")
    convs: list[SourceConversation] = []
    skipped = 0
    for raw in sorted(src.conversations(), key=lambda c: c.get("created_at") or ""):
        msgs = src.messages(raw["slug"])
        kept = [m for m in msgs if m.get("visibility", 0) in COPIED_VISIBILITY]
        skipped += len(msgs) - len(kept)
        category = (raw.get("category") or {}).get("slug") or ""
        sc = SourceConversation(raw["slug"], raw.get("subject") or "", int(raw.get("status") or 0), list(raw.get("tag_list") or []),
                                raw.get("author") or {}, category, _assignee_email(raw), msgs, kept)
        target = settings.channel_map.get(category, category)
        if target not in dst_slugs:
            problems.append(f"{raw['slug']}: channel {category!r} has no channel {target!r} in brand {dst.brand}")
        if not kept:
            problems.append(f"{raw['slug']}: no message can be copied")
        if not (sc.author.get("email")):
            problems.append(f"{raw['slug']}: the author has no email")
        convs.append(sc)
    return Plan(convs, sorted(set(problems)), skipped)


@dataclass
class Report:
    created: list[str] = field(default_factory=list)
    resumed: list[str] = field(default_factory=list)       # a copy existed but lacked messages or the right status
    unchanged: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)
    source_times: dict[str, list[str]] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"created": self.created, "resumed": self.resumed, "unchanged": self.unchanged, "failed": self.failed,
                "source_times": self.source_times}


def _copy_one(dst: ReamazeClient, src_brand: str, sc: SourceConversation, settings: Settings) -> str:
    tag = marker(src_brand, sc.slug)
    ids = [origin_id(src_brand, sc.slug, i) for i in range(len(sc.kept))]
    found = dst.find_by_tag(tag)
    if len(found) > 1:
        raise ReamazeError(f"{len(found)} conversations in {dst.brand} carry {tag}: remove the extra ones and run again")
    outcome = "unchanged"
    if found:
        slug = found[0]["slug"]
    else:
        first = sc.kept[0]
        conv = {"subject": sc.subject, "category": settings.channel_map.get(sc.category, sc.category),
                "tag_list": sorted(set(sc.tags) | {tag}), "status": sc.status,
                "user": {"name": sc.author.get("name") or "", "email": sc.author["email"]},
                "message": {"body": body_for(first, settings.date_footer), "visibility": first.get("visibility", 0),
                            "origin_id": ids[0], **QUIET}}
        atts = [a["url"] for a in first.get("attachments") or [] if a.get("url")]
        if atts:
            conv["message"]["attachments"] = atts
        if settings.keep_assignee and sc.assignee:
            conv["assignee"] = sc.assignee
        created = dst.create_conversation(conv, recheck=lambda: (dst.find_by_tag(tag) or [None])[0])
        slug, outcome = created["slug"], "created"
    have = {m.get("origin_id") for m in dst.messages(slug)}
    done = 0
    while done < len(ids) and ids[done] in have:
        done += 1
    if any(i in have for i in ids[done:]):
        raise ReamazeError(f"{slug} holds a later message but not an earlier one: it needs a person to look at it")
    for i in range(done, len(sc.kept)):
        m = sc.kept[i]
        payload = {"body": body_for(m, settings.date_footer), "visibility": m.get("visibility", 0), "origin_id": ids[i],
                   "user": _user(m), **QUIET}
        atts = [a["url"] for a in m.get("attachments") or [] if a.get("url")]
        if atts:
            payload["attachments"] = atts
        dst.add_message(slug, payload,
                        recheck=lambda i=i: {"origin_id": ids[i]} if ids[i] in {x.get("origin_id") for x in dst.messages(slug)} else None)
        outcome = "resumed" if outcome == "unchanged" else outcome
    touched = outcome != "unchanged"
    if touched:                                    # a finished copy is never touched again: the team may already be working in it
        cur = dst.conversation(slug)
        patch: dict = {}
        if int(cur.get("status") or 0) != sc.status:
            patch["status"] = sc.status             # a message written after the status was set can have moved it
        want = set(sc.tags) | {tag}
        if not want <= set(cur.get("tag_list") or []):
            patch["tag_list"] = sorted(set(cur.get("tag_list") or []) | want)
        if patch:
            dst.update_conversation(slug, patch)
    return outcome


def migrate(src: ReamazeClient, dst: ReamazeClient, settings: Settings | None = None, *, plan: Plan | None = None) -> Report:
    settings = settings or Settings()
    plan = plan or make_plan(src, dst, settings)
    if plan.problems:
        raise MigrationRefused(plan.problems)
    report = Report()
    for sc in plan.conversations:
        report.source_times[sc.slug] = [m.get("created_at") or "" for m in sc.kept]
        try:
            outcome = _copy_one(dst, src.brand, sc, settings)
        except ReamazeError as e:
            if e.status in (401, 403):
                raise                                              # a bad token fails every call, so stop at once
            report.failed[sc.slug] = str(e)
            continue
        getattr(report, outcome).append(sc.slug)
    return report


# ---- the check --------------------------------------------------------------------------------------------------------

def verify(src: ReamazeClient, dst: ReamazeClient, settings: Settings | None = None, *, plan: Plan | None = None) -> list[str]:
    """Reads the target back and compares it with the source. An empty list means every conversation is there once, in the right
    channel of the right brand, with the same status, tags and messages in the same order."""
    settings = settings or Settings()
    plan = plan or make_plan(src, dst, settings)
    problems = list(plan.problems)
    dst_channels = {c["slug"]: c for c in dst.channels()}
    by_marker: dict[str, list[dict]] = {}
    for c in dst.conversations():
        for t in c.get("tag_list") or []:
            if t.startswith(f"mig_{src.brand.lower()}_"):
                by_marker.setdefault(t, []).append(c)
    expected = {marker(src.brand, sc.slug) for sc in plan.conversations}
    for t in sorted(set(by_marker) - expected):
        problems.append(f"{t}: a copy in {dst.brand} with no conversation behind it in {src.brand}")
    for sc in plan.conversations:
        tag = marker(src.brand, sc.slug)
        hits = by_marker.get(tag, [])
        if not hits:
            problems.append(f"{sc.slug}: not in {dst.brand}")
            continue
        if len(hits) > 1:
            problems.append(f"{sc.slug}: copied {len(hits)} times")
            continue
        c = hits[0]
        want_cat = settings.channel_map.get(sc.category, sc.category)
        got_cat = (c.get("category") or {}).get("slug")
        if got_cat != want_cat:
            problems.append(f"{sc.slug}: in channel {got_cat!r}, expected {want_cat!r}")
        elif (dst_channels.get(got_cat, {}).get("brand") or {}).get("url", dst.brand) != dst.brand:
            problems.append(f"{sc.slug}: channel {got_cat!r} is not a channel of brand {dst.brand}")
        if c.get("subject") != sc.subject:
            problems.append(f"{sc.slug}: subject differs")
        if int(c.get("status") or 0) != sc.status:
            problems.append(f"{sc.slug}: status {c.get('status')} instead of {sc.status}")
        if (c.get("author") or {}).get("email") != sc.author.get("email"):
            problems.append(f"{sc.slug}: author differs")
        missing_tags = set(sc.tags) - set(c.get("tag_list") or [])
        if missing_tags:
            problems.append(f"{sc.slug}: tags missing {sorted(missing_tags)}")
        got = dst.messages(c["slug"])
        if len(got) != len(sc.kept):
            problems.append(f"{sc.slug}: {len(got)} messages instead of {len(sc.kept)}")
            continue
        for i, (a, b) in enumerate(zip(sc.kept, got)):
            if body_for(a, settings.date_footer) != (b.get("body") or ""):
                problems.append(f"{sc.slug}: message {i + 1} text differs")
            elif a.get("visibility", 0) != b.get("visibility", 0):
                problems.append(f"{sc.slug}: message {i + 1} visibility differs")
            elif _user(a)["email"] != _user(b)["email"]:
                problems.append(f"{sc.slug}: message {i + 1} sender differs")
            elif [x.get("file_file_name") for x in a.get("attachments") or []] != [x.get("file_file_name") for x in b.get("attachments") or []]:
                problems.append(f"{sc.slug}: message {i + 1} attachments differ")
    return problems


def strip_markers(src: ReamazeClient, dst: ReamazeClient) -> int:
    """After a clean verify: remove the marker tags. Returns how many conversations changed."""
    changed = 0
    for c in dst.conversations():
        tags = list(c.get("tag_list") or [])
        keep = [t for t in tags if not t.startswith(f"mig_{src.brand.lower()}_")]
        if keep != tags:
            dst.update_conversation(c["slug"], {"tag_list": keep})
            changed += 1
    return changed


# ---- command line -----------------------------------------------------------------------------------------------------

def _client(prefix: str, brand: str) -> ReamazeClient:
    email, token = os.environ.get(f"REAMAZE_{prefix}_EMAIL"), os.environ.get(f"REAMAZE_{prefix}_TOKEN")
    if not email or not token:
        raise SystemExit(f"set REAMAZE_{prefix}_EMAIL and REAMAZE_{prefix}_TOKEN (the login email and API token of a user of the {brand} brand)")
    return ReamazeClient(brand, email, token)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m agent.reamaze", description="Copy one Re:amaze brand into another and verify the copy.")
    ap.add_argument("command", choices=["plan", "run", "verify", "strip-markers"])
    ap.add_argument("--from", dest="src", required=True, help="source brand (the host prefix of https://BRAND.reamaze.io)")
    ap.add_argument("--to", dest="dst", required=True, help="target brand")
    ap.add_argument("--map", action="append", default=[], metavar="SRC=DST", help="channel slug in the source = channel slug in the target")
    ap.add_argument("--date-footer", action="store_true", help="append the original send time to each message body")
    ap.add_argument("--keep-assignee", action="store_true")
    ap.add_argument("--report", help="write the report as JSON to this path")
    a = ap.parse_args(argv)
    settings = Settings(dict(m.split("=", 1) for m in a.map), a.keep_assignee, a.date_footer)
    src, dst = _client("SRC", a.src), _client("DST", a.dst)
    out: dict = {}
    code = 0
    try:
        if a.command == "plan":
            out = make_plan(src, dst, settings).summary()
            code = 1 if out["problems"] else 0
        elif a.command == "run":
            plan = make_plan(src, dst, settings)
            out = {"plan": plan.summary()}
            if plan.problems:
                code = 1
            else:
                out["report"] = migrate(src, dst, settings, plan=plan).as_dict()
                out["verify"] = verify(src, dst, settings, plan=plan)
                code = 1 if out["verify"] or out["report"]["failed"] else 0
        elif a.command == "verify":
            out = {"problems": verify(src, dst, settings)}
            code = 1 if out["problems"] else 0
        else:
            problems = verify(src, dst, settings)
            if problems:
                out, code = {"refused": "verify is not clean", "problems": problems}, 1
            else:
                out = {"changed": strip_markers(src, dst)}
    except (ReamazeError, MigrationRefused) as e:
        out, code = {"error": str(e)}, 1
    text = json.dumps(out, indent=2, default=str)
    if a.report:
        with open(a.report, "w", encoding="utf-8") as fh:
            fh.write(text)
    print(text)
    return code


if __name__ == "__main__":
    sys.exit(main())
