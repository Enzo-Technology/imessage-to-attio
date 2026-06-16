#!/usr/bin/env python3
"""
iMessage -> Attio diarizer (local, business-contacts-only).

Pipeline:
  chat.db (handles)  --bridge-->  AddressBook (phone->name+email)
                                       |
                                       v
                              Attio people (match by email, else name)
                                       |
  imessage-exporter (diarized text) ---+--> POST /v2/notes (one per day)

Two commands:
  setup   Discover your iMessage threads, resolve each to an Attio person via the
          local Contacts bridge, and let you approve/skip which ones to sync.
          Email matches are auto-proposed; name-only matches require your y/n.
          Writes the approved mapping to ~/.imessage-to-attio/imessage_sync.json.

  sync    For approved threads only: export new messages since each thread's
          watermark with imessage-exporter, diarize them, and post one markdown
          note per calendar day onto the matched Attio person. Advances watermarks.

Prerequisites:
  - Full Disk Access for this terminal (reads ~/Library/Messages/chat.db and the
    AddressBook sqlite directly).
  - `imessage-exporter` on PATH (brew install imessage-exporter) — used by `sync`.
  - ATTIO_API_KEY (env var or ~/.imessage-to-attio/.env file); scope note:read-write.

Nothing is sent anywhere except diarized transcripts for the business contacts you
explicitly approve. Reads of chat.db / AddressBook are strictly read-only.

Usage (see README.md for the full guide, AGENTS.md for agent operation):
  python3 imessage_to_attio.py check             # verify prerequisites first
  python3 imessage_to_attio.py setup --since 2025-01-01 --me-email you@co.com
  python3 imessage_to_attio.py sync --dry-run    # preview, writes nothing
  python3 imessage_to_attio.py sync
  python3 imessage_to_attio.py list
  python3 imessage_to_attio.py remove "jane"    # undo a bad match
  python3 imessage_to_attio.py install-cron --at 08:00 --auto-discover email
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from typing import NoReturn
from datetime import date, datetime, time, timedelta, timezone

import httpx

# ---------- Constants ----------

ATTIO_API = "https://api.attio.com/v2"
CHAT_DB = os.path.expanduser("~/Library/Messages/chat.db")
ADDRESSBOOK_GLOBS = [
    "~/Library/Application Support/AddressBook/Sources/*/AddressBook-v22.abcddb",
    "~/Library/Application Support/AddressBook/AddressBook-v22.abcddb",
]
APP_HOME = os.path.expanduser(os.environ.get("IMESSAGE_TO_ATTIO_HOME", "~/.imessage-to-attio"))
CONFIG_PATH = os.path.join(APP_HOME, "imessage_sync.json")
DEFAULT_ENV_FILE = os.path.join(APP_HOME, ".env")

# Apple Core Data epoch (2001-01-01) -> Unix epoch, for chat.db message.date.
APPLE_EPOCH_OFFSET = 978_307_200

# imessage-exporter timestamp line, e.g. "Jun 09, 2026  7:50:02 PM (Read by ...)"
TS_RE = re.compile(r"^([A-Z][a-z]{2} \d{1,2}, \d{4}\s+\d{1,2}:\d{2}:\d{2}\s+[AP]M)")
ATTACHMENT_RE = re.compile(r"^/Users/.*/Attachments/.*?/([^/]+)$")


# ---------- Small helpers ----------

def last10(value: str) -> str | None:
    """Normalize a phone/handle to its last 10 digits (our universal join key)."""
    digits = re.sub(r"\D", "", value or "")
    return digits[-10:] if len(digits) >= 10 else None


def die(msg: str) -> NoReturn:
    print(f"ERROR: {msg}", file=sys.stderr)
    raise SystemExit(1)


def load_dotenv(path: str) -> None:
    """Populate os.environ from a simple KEY=VALUE .env file (real env wins).

    Lets the launchd cron job read ATTIO_API_KEY from ~/.imessage-to-attio/.env instead of
    embedding the secret in the plist. A real env var always wins over the file.
    """
    if not path or not os.path.exists(path):
        return
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def write_env_file(path: str, values: dict[str, str]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        for k, v in values.items():
            f.write(f"{k}={v}\n")
    os.chmod(path, 0o600)


def attio_key() -> str:
    key = os.environ.get("ATTIO_API_KEY", "").strip()
    if not key:
        die("ATTIO_API_KEY not set. Provide it as an env var or in "
            f"{DEFAULT_ENV_FILE} (KEY=VALUE).")
    return key


def attio_client() -> httpx.Client:
    return httpx.Client(
        base_url=ATTIO_API,
        headers={
            "Authorization": f"Bearer {attio_key()}",
            "Content-Type": "application/json",
        },
        timeout=60.0,
    )


# ---------- The Contacts bridge (AddressBook sqlite, read-only) ----------

def load_bridge() -> dict[str, dict]:
    """Build {phone_last10: {"name": str, "emails": [str, ...]}} from AddressBook.

    This is the join that makes the whole thing work: chat.db gives us a phone,
    Attio is keyed on email/name — the local Contacts card carries both.
    """
    dbs: list[str] = []
    for pat in ADDRESSBOOK_GLOBS:
        dbs.extend(glob.glob(os.path.expanduser(pat)))
    if not dbs:
        die("no AddressBook DB found (Full Disk Access required, or no Contacts).")

    bridge: dict[str, dict] = {}
    read_ok = False  # did we successfully read at least one AddressBook DB?
    for path in dbs:
        try:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        except sqlite3.OperationalError:
            continue
        # name per record
        try:
            people = {
                pk: " ".join(
                    p for p in (first, last) if p
                ).strip()
                or (org or "")
                for pk, first, last, org in con.execute(
                    "SELECT Z_PK, ZFIRSTNAME, ZLASTNAME, ZORGANIZATION FROM ZABCDRECORD"
                )
            }
        except sqlite3.OperationalError:
            con.close()
            continue
        emails_by_owner: dict[int, list[str]] = {}
        for owner, addr in con.execute(
            "SELECT ZOWNER, ZADDRESS FROM ZABCDEMAILADDRESS WHERE ZADDRESS IS NOT NULL"
        ):
            emails_by_owner.setdefault(owner, []).append(addr.strip().lower())
        for owner, number in con.execute(
            "SELECT ZOWNER, ZFULLNUMBER FROM ZABCDPHONENUMBER WHERE ZFULLNUMBER IS NOT NULL"
        ):
            key = last10(number)
            if not key:
                continue
            entry = bridge.setdefault(key, {"name": "", "emails": []})
            if not entry["name"]:
                entry["name"] = people.get(owner, "")
            for em in emails_by_owner.get(owner, []):
                if em not in entry["emails"]:
                    entry["emails"].append(em)
        read_ok = True
        con.close()
    # Files existed but none could be read -> almost always Full Disk Access denied.
    if not read_ok:
        die("AddressBook DB present but unreadable — grant Full Disk Access to this "
            "terminal/interpreter, then retry.")
    return bridge


# ---------- chat.db discovery (setup) ----------

def detect_self(bridge: dict, index: "PeopleIndex") -> dict:
    """Best-effort device-owner identity, so self-exclusion + the note label work
    without manual flags.

    Identifiers come from chat.db's `chat.account_login` (the local iMessage account
    each conversation used, e.g. "E:you@icloud.com" or "P:+15551234567"). The display
    name is resolved by looking that owner email/phone up in Attio, then Contacts.
    Everything is overridable via --me-email/--me-name/--me-phone.
    """
    out: dict[str, list[str]] = {"emails": [], "phones": [], "names": []}
    try:
        con = sqlite3.connect(f"file:{CHAT_DB}?mode=ro", uri=True)
        rows = con.execute(
            "SELECT DISTINCT account_login FROM chat WHERE account_login IS NOT NULL"
        ).fetchall()
        con.close()
    except sqlite3.OperationalError:
        return out  # no FDA or column absent — caller falls back to flags
    for (login,) in rows:
        val = login[2:] if login[:2] in ("E:", "P:") else login
        if "@" in val:
            e = val.strip().lower()
            if e and e not in out["emails"]:
                out["emails"].append(e)
        else:
            k = last10(val)
            if k and k not in out["phones"]:
                out["phones"].append(k)
    # name: prefer the owner's Attio person, else their Contacts card
    for e in out["emails"]:
        recs = index.by_email.get(e.lower())
        if recs and recs[0]["name"]:
            out["names"].append(recs[0]["name"])
            break
    if not out["names"]:
        for k in out["phones"]:
            nm = bridge.get(k, {}).get("name")
            if nm:
                out["names"].append(nm)
                break
    return out



def discover_threads(since: datetime | None, min_messages: int) -> list[dict]:
    """Per-counterparty stats from chat.db: phone handle, count, last-activity.

    Read-only; reads no message text (only handle, direction, date).
    """
    if not os.path.exists(CHAT_DB):
        die(f"no Messages DB at {CHAT_DB}")
    try:
        con = sqlite3.connect(f"file:{CHAT_DB}?mode=ro", uri=True)
    except sqlite3.OperationalError as e:
        die(f"cannot open chat.db (Full Disk Access?). detail: {e}")

    rows = con.execute(
        """
        SELECT h.id AS handle, COUNT(*) AS n, MAX(m.date) AS last_date
        FROM message m JOIN handle h ON m.handle_id = h.ROWID
        WHERE h.id IS NOT NULL
        GROUP BY h.id
        """
    ).fetchall()
    con.close()

    threads: dict[str, dict] = {}
    for handle, n, last_date in rows:
        key = last10(handle)
        if not key:
            continue  # email-handle iMessages: skip for v1 (phone bridge only)
        last_iso = _apple_ns_to_iso(last_date)
        if since and last_iso and datetime.fromisoformat(last_iso) < since:
            continue
        # collapse a person's multiple handles onto the last-10 key
        t = threads.setdefault(
            key, {"key": key, "handle": handle, "messages": 0, "last": last_iso}
        )
        t["messages"] += n
        if last_iso and (t["last"] is None or last_iso > t["last"]):
            t["last"] = last_iso
    out = [t for t in threads.values() if t["messages"] >= min_messages]
    out.sort(key=lambda t: t["last"] or "", reverse=True)
    return out


def _apple_ns_to_iso(date_ns: int | None) -> str | None:
    if not date_ns:
        return None
    seconds = date_ns / 1e9 if date_ns > 1_000_000_000_000 else date_ns
    try:
        return datetime.fromtimestamp(
            seconds + APPLE_EPOCH_OFFSET, tz=timezone.utc
        ).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


# ---------- Attio matching (fetch-all-once, match locally) ----------

def _record_summary(rec: dict) -> dict:
    vals = rec.get("values", {})
    rid = rec["id"]["record_id"]
    nm = vals.get("name") or [{}]
    name = nm[0].get("full_name", "") or ""
    first = nm[0].get("first_name", "") or ""
    emails = [e.get("email_address", "") for e in vals.get("email_addresses", [])]
    phones = [
        p.get("phone_number") or p.get("original_phone_number") or ""
        for p in vals.get("phone_numbers", [])
    ]
    title = (vals.get("job_title") or [{}])[0].get("value", "") or ""
    return {
        "record_id": rid, "name": name, "first": first,
        "emails": [e for e in emails if e], "phones": [p for p in phones if p],
        "title": title,
    }


def fetch_all_people(client: httpx.Client) -> list[dict]:
    """One paginated pull of every person. ~517 records in a few seconds — far
    faster than per-thread queries, and lets us match + show detail locally."""
    people: list[dict] = []
    offset = 0
    while True:
        r = client.post(
            "/objects/people/records/query", json={"limit": 500, "offset": offset}
        )
        r.raise_for_status()
        data = r.json().get("data", [])
        people.extend(_record_summary(rec) for rec in data)
        if len(data) < 500:
            break
        offset += 500
    return people


class PeopleIndex:
    """Local indexes over Attio people for instant email/phone/name matching."""

    def __init__(self, people: list[dict]):
        # All indexes map key -> list of records, so shared emails/phones/names are
        # detected as ambiguous (downgraded to reviewed) rather than silently
        # resolving to whichever record happened to be fetched first.
        self.by_email: dict[str, list[dict]] = {}
        self.by_phone: dict[str, list[dict]] = {}
        self.by_full: dict[str, list[dict]] = {}
        for p in people:
            for e in p["emails"]:
                self.by_email.setdefault(e.lower(), []).append(p)
            for ph in p["phones"]:
                k = last10(ph)
                if k:
                    self.by_phone.setdefault(k, []).append(p)
            if p["name"]:
                self.by_full.setdefault(p["name"].lower().strip(), []).append(p)

    def match(self, name: str, emails: list[str], phone_key: str | None) -> dict | None:
        """Return a single UNAMBIGUOUS match, else None.

        Only three signals are trusted, and only when they resolve to exactly one
        person: a shared email, a shared phone, or an ambiguous name are all treated
        as "no match" (skipped) rather than a guess. NO first-name matching — it
        produces false positives (e.g. "Jeremy Burke" → "Jeremy Seltzer").
        """
        for e in emails:
            recs = self.by_email.get(e.lower())
            if recs and len(recs) == 1:
                return {"record": recs[0], "method": "email", "confidence": "high",
                        "basis": f"email {e}", "candidates": recs}
        if phone_key:
            recs = self.by_phone.get(phone_key)
            if recs and len(recs) == 1:
                return {"record": recs[0], "method": "phone", "confidence": "high",
                        "basis": "phone", "candidates": recs}
        nl = (name or "").lower().strip()
        recs = self.by_full.get(nl)
        if recs and len(recs) == 1:
            return {"record": recs[0], "method": "name", "confidence": "high",
                    "basis": "full-name exact", "candidates": recs}
        return None


def create_note(client: httpx.Client, record_id: str, title: str, content: str) -> str:
    r = client.post(
        "/notes",
        json={
            "data": {
                "parent_object": "people",
                "parent_record_id": record_id,
                "title": title,
                "format": "markdown",
                "content": content,
            }
        },
    )
    if r.status_code == 403:
        die("Attio returned 403 on note creation — your API key is missing the "
            "'note:read-write' scope. Add it in Attio → Settings → Developers → "
            "your API key (or create a new key with it), then update ATTIO_API_KEY.")
    r.raise_for_status()
    return r.json()["data"]["id"]["note_id"]


# ---------- imessage-exporter + parsing (sync) ----------

def run_exporter(since: str, outdir: str) -> None:
    if not shutil.which("imessage-exporter"):
        die("imessage-exporter not on PATH (brew install imessage-exporter).")
    cmd = [
        "imessage-exporter",
        "-f", "txt",
        "-c", "disabled",
        "-s", since,
        "-o", outdir,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        die(f"imessage-exporter failed: {res.stderr.strip() or res.stdout.strip()}")


def parse_thread(path: str) -> list[dict]:
    """Parse an exporter .txt into messages [{dt, speaker, is_from_me, text}]."""
    msgs: list[dict] = []
    cur: dict | None = None
    state: str | None = None
    for raw in open(path, encoding="utf-8"):
        line = raw.rstrip("\n")
        m = TS_RE.match(line)
        if m:
            if cur:
                msgs.append(cur)
            cur = {"dt": _parse_dt(m.group(1)), "speaker": None, "lines": []}
            state = "await_speaker"
            continue
        if cur is None:
            continue
        if line == "Tapbacks:":
            state = "tapbacks"
            continue
        if state == "tapbacks":
            if line.startswith("    ") or line == "":
                continue
            state = "body"
        if state == "await_speaker":
            cur["speaker"] = line
            state = "body"
            continue
        if state == "body":
            if line == "":
                continue
            att = ATTACHMENT_RE.match(line)
            cur["lines"].append(f"[attachment: {att.group(1)}]" if att else line)
    if cur:
        msgs.append(cur)
    for x in msgs:
        x["is_from_me"] = x["speaker"] == "Me"
        x["text"] = " ".join(x["lines"]).strip()
    return [x for x in msgs if x["dt"] is not None]


def _parse_dt(s: str) -> datetime | None:
    s = re.sub(r"\s+", " ", s).strip()
    try:
        return datetime.strptime(s, "%b %d, %Y %I:%M:%S %p")
    except ValueError:
        return None


# ---------- Config ----------

def load_config() -> dict:
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH) as f:
            return json.load(f)
    return {"threads": {}}


def save_config(cfg: dict) -> None:
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    with open(CONFIG_PATH, "w") as f:
        json.dump(cfg, f, indent=2)


# ---------- Commands ----------

# Auto-match policy: which match confidences are accepted WITHOUT human review.
#   "email" -> only deterministic email matches auto-approve; name matches reviewed
#   "name"  -> email AND name matches auto-approve (most aggressive; headless-friendly)
#   "none"  -> nothing auto; every match reviewed
AUTO_LEVELS = ("none", "email", "name")


def _approval(t: dict, name: str, match: dict) -> dict:
    rec = match["record"]
    return {
        "handle": t["handle"],
        "contact_name": name,
        "attio_record_id": rec["record_id"],
        "attio_name": rec["name"],
        "attio_email": (rec["emails"] or [""])[0],
        "match_method": match["method"],
        "match_basis": match["basis"],
        "last_synced_dt": None,
    }


def _is_auto(match: dict, auto: str) -> bool:
    """Is this match auto-approved (no review) under the given policy?

    Only HIGH-confidence matches ever auto-approve. Weak name matches (first-name
    only, or ambiguous full-name) are always reviewed, even under --auto name.
    """
    method, conf = match["method"], match["confidence"]
    if conf != "high":
        return False
    if auto == "name":
        return method in ("email", "phone", "name")
    if auto == "email":
        return method in ("email", "phone")
    return False


def _is_self(match: dict, name: str, t: dict, me: dict) -> bool:
    """True if this thread is the device owner talking to themselves."""
    rec = match["record"]
    mails = {e.lower() for e in rec["emails"]}
    if mails & {e.lower() for e in me.get("emails", [])}:
        return True
    if name and name.lower() in {n.lower() for n in me.get("names", [])}:
        return True
    if t["key"] in {last10(p) for p in me.get("phones", []) if last10(p)}:
        return True
    return False


def _fmt_person(rec: dict) -> str:
    email = (rec["emails"] or ["—"])[0]
    title = f", {rec['title']}" if rec["title"] else ""
    return f"{rec['name']} <{email}>{title}"


def _fmt_candidate(match: dict, name: str, t: dict) -> str:
    last = (t["last"] or "")[:10]
    return (
        f"  iMessage: {name or t['handle']}  ({t['messages']} msgs, last {last})\n"
        f"  Attio:    {_fmt_person(match['record'])}\n"
        f"  match:    {match['method']} — {match['basis']}"
    )


def discover_and_match(
    index: PeopleIndex,
    bridge: dict,
    threads: list[dict],
    cfg: dict,
    me: dict,
    *,
    auto: str,
    interactive: bool,
    verbose: bool = True,
) -> int:
    """Resolve new threads to Attio people and record approve/skip decisions.

    Shared by `setup` (interactive review) and `sync --auto-discover` (headless).
    Matching is local (no per-thread HTTP). High-confidence matches above the
    `auto` threshold are approved silently; weaker ones are prompted when
    interactive, else left undecided for a later human `setup`.
    """
    approved = 0
    for t in threads:
        if t["key"] in cfg["threads"]:
            continue
        card = bridge.get(t["key"])
        name = card["name"] if card else ""
        emails = card["emails"] if card else []
        # Match by email/phone/name; works even without a Contacts card if Attio
        # itself has the phone number.
        match = index.match(name, emails, phone_key=t["key"])
        if not match:
            continue  # not in Attio -> not a business contact

        if _is_self(match, name, t, me):
            cfg["threads"][t["key"]] = {"skipped": True, "reason": "self",
                                        "handle": t["handle"]}
            if verbose:
                print(f"[skip self] {name or t['handle']}")
            continue

        if _is_auto(match, auto):
            if verbose:
                print(f"[auto:{match['method']}] {name or t['handle']} "
                      f"-> {match['record']['name']}")
            cfg["threads"][t["key"]] = _approval(t, name, match)
            approved += 1
        elif interactive:
            print("\n" + _fmt_candidate(match, name, t))
            if input("    sync this thread? [y/N] ").strip().lower() == "y":
                cfg["threads"][t["key"]] = _approval(t, name, match)
                approved += 1
            else:
                cfg["threads"][t["key"]] = {"skipped": True, "handle": t["handle"]}
        else:
            continue  # non-interactive + below threshold: leave for a human run
        # Persist after every decision so an interrupted run never loses progress.
        save_config(cfg)
    return approved


def _load_me(cfg: dict, args: argparse.Namespace) -> dict:
    """Self-identity used to exclude you-talking-to-yourself threads. Persisted in
    config; extendable via --me-email / --me-name / --me-phone."""
    me = cfg.setdefault("me", {"emails": [], "names": [], "phones": []})
    for field, vals in (("emails", getattr(args, "me_email", None)),
                        ("names", getattr(args, "me_name", None)),
                        ("phones", getattr(args, "me_phone", None))):
        for v in (vals or []):
            if v not in me[field]:
                me[field].append(v)
    return me


def cmd_setup(args: argparse.Namespace) -> int:
    if args.auto not in AUTO_LEVELS:
        die(f"--auto must be one of {AUTO_LEVELS}")
    since = (
        datetime.fromisoformat(args.since).replace(tzinfo=timezone.utc)
        if args.since
        else None
    )
    cfg = load_config()
    me = _load_me(cfg, args)
    print("Reading Contacts bridge (AddressBook)...")
    bridge = load_bridge()
    print(f"  {len(bridge)} contacts with a phone number indexed.")
    print("Fetching Attio people...")
    client = attio_client()
    index = PeopleIndex(fetch_all_people(client))
    # Auto-detect device-owner identity (explicit --me-* values, applied above, take
    # precedence — e.g. me["names"][0] stays your chosen label).
    detected = detect_self(bridge, index)
    for field, vals in detected.items():
        for v in vals:
            if v not in me[field]:
                me[field].append(v)
    if me["names"]:
        print(f"  owner identity: {me['names'][0]} "
              f"({len(me['emails'])} email(s), {len(me['phones'])} phone(s))")
    print("Discovering iMessage threads (chat.db)...")
    threads = discover_threads(since, args.min_messages)
    print(f"  {len(threads)} threads with >= {args.min_messages} messages.")

    approved = discover_and_match(
        index, bridge, threads, cfg, me,
        auto=args.auto, interactive=not args.non_interactive,
    )
    save_config(cfg)
    syncable = sum(1 for v in cfg["threads"].values() if not v.get("skipped"))
    print(f"\nApproved {approved} new this run. {syncable} threads queued for sync.")
    print(f"Config: {CONFIG_PATH}")
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    cfg = load_config()
    client = attio_client()

    # Optional headless discovery: auto-add NEW contacts before syncing.
    # off -> only sync pre-approved threads (safest; default).
    # email/name -> auto-approve new matches at that confidence, no review.
    if args.auto_discover != "off":
        print(f"Auto-discovering new threads (auto={args.auto_discover})...")
        me = cfg.get("me", {"emails": [], "names": [], "phones": []})
        bridge = load_bridge()
        index = PeopleIndex(fetch_all_people(client))
        threads = discover_threads(None, args.min_messages)
        n = discover_and_match(
            index, bridge, threads, cfg, me,
            auto=args.auto_discover, interactive=False, verbose=True,
        )
        if n and not args.dry_run:
            save_config(cfg)
        print(f"  auto-approved {n} new thread(s).")

    active = {k: v for k, v in cfg["threads"].items() if not v.get("skipped")}
    if not active:
        die("no approved threads. run `setup` first (or `sync --auto-discover email`).")

    # Label for the device owner's own messages in notes (falls back to "Me").
    # Set it with `setup --me-name "Your Name"`.
    owner_name = next(iter(cfg.get("me", {}).get("names", [])), "Me")

    # Export start = earliest point any active thread still needs. A thread that
    # has synced before resumes from its watermark; a NEVER-synced thread needs its
    # full history (else approved-but-older threads silently never post — their last
    # message can predate any fixed backfill). --backfill-days caps how far back a
    # never-synced thread reaches (0 = unlimited / full history).
    # `floor` = how far back a NEVER-synced thread reaches: --since wins, else a
    # --backfill-days cap, else full history. Resumed threads always use their own
    # watermark (so --since limits backfill noise without leaving gaps).
    if getattr(args, "since", None):
        floor = datetime.fromisoformat(args.since)
    elif args.backfill_days:
        floor = datetime.now() - timedelta(days=args.backfill_days)
    else:
        floor = datetime(2000, 1, 1)
    since_candidates = [
        datetime.fromisoformat(v["last_synced_dt"]) if v.get("last_synced_dt") else floor
        for v in active.values()
    ]
    since_dt = min(since_candidates)
    # Export a day earlier than strictly needed: the exporter's -s is date-granular
    # and local-tz, so a margin avoids missing near-midnight messages. Re-exported
    # already-synced messages are dropped by the per-message watermark filter below.
    since_str = (since_dt - timedelta(days=1)).strftime("%Y-%m-%d")
    # Only post days that are fully CLOSED (strictly before today, local time).
    # Today's messages are held until the day ends, so an active thread on an
    # hourly cron yields exactly one note per day, not one per run.
    today = datetime.now().date()
    print(f"Exporting messages since {since_str} (posting closed days < {today}) ...")

    tmp = tempfile.mkdtemp(prefix="imessage_to_attio_")
    try:
        run_exporter(since_str, tmp)
        total_notes = 0
        for path in glob.glob(os.path.join(tmp, "*.txt")):
            fname = os.path.basename(path)[:-4]
            if "," in fname:
                continue  # group chat: skip in v1
            key = last10(fname)
            if key not in active:
                continue
            meta = active[key]
            wm = meta.get("last_synced_dt")
            wm_dt = datetime.fromisoformat(wm) if wm else None

            msgs = [m for m in parse_thread(path) if not wm_dt or m["dt"] > wm_dt]
            # group into one note per calendar day; drop the still-open current day
            by_day: dict[str, list[dict]] = {}
            for m in msgs:
                if m["dt"].date() < today:
                    by_day.setdefault(m["dt"].date().isoformat(), []).append(m)
            if not by_day:
                continue

            for day, day_msgs in sorted(by_day.items()):
                title = f"iMessage — {meta['attio_name']} — {day}"
                content = _render_note(meta["attio_name"], owner_name, day_msgs)
                if args.dry_run:
                    print(f"  [dry-run] would post: {title} ({len(day_msgs)} turns)")
                    total_notes += 1
                    continue
                create_note(client, meta["attio_record_id"], title, content)
                # Advance the watermark to end-of-day and persist immediately, so a
                # failure on a later day never re-posts the days already done.
                eod = datetime.combine(date.fromisoformat(day), time(23, 59, 59))
                meta["last_synced_dt"] = eod.isoformat()
                save_config(cfg)
                print(f"  posted: {title} ({len(day_msgs)} turns)")
                total_notes += 1

        print(f"\n{'Would post' if args.dry_run else 'Posted'} {total_notes} note(s).")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return 0


def _render_note(contact_name: str, owner_name: str, msgs: list[dict]) -> str:
    lines = []
    for m in msgs:
        who = owner_name if m["is_from_me"] else contact_name
        hm = m["dt"].strftime("%H:%M")
        text = m["text"] or "[no text]"
        lines.append(f"**{hm} {who}:** {text}")
    return "\n\n".join(lines)


def cmd_list(args: argparse.Namespace) -> int:
    cfg = load_config()
    active = {k: v for k, v in cfg["threads"].items() if not v.get("skipped")}
    skipped = sum(1 for v in cfg["threads"].values() if v.get("skipped"))
    print(f"{len(active)} synced threads, {skipped} skipped.\n")
    for v in sorted(active.values(), key=lambda x: x.get("attio_name", "")):
        wm = v.get("last_synced_dt") or "never"
        email = v.get("attio_email", "")
        print(f"  {v['attio_name']:<24} {email:<28} via {v['match_method']:<5} "
              f"last_synced={wm}")
    return 0


def cmd_remove(args: argparse.Namespace) -> int:
    """Delete thread decision(s) matching a query (name/email/handle substring).

    Use this to undo a bad match (e.g. a weak first-name one). Removed threads are
    forgotten — a later `setup` will offer them again. Use --block to instead mark
    them permanently skipped so they never reappear.
    """
    cfg = load_config()
    q = args.query.strip().lower()
    if len(q) < 2:
        die("query too short — use at least 2 characters to avoid mass deletion.")
    hits = {
        k: v for k, v in cfg["threads"].items()
        if q in (v.get("attio_name", "") + v.get("contact_name", "")
                 + v.get("attio_email", "") + v.get("handle", "")).lower()
    }
    if not hits:
        print(f"No threads match {args.query!r}.")
        return 0
    for v in hits.values():
        tag = "skipped" if v.get("skipped") else "SYNCED"
        print(f"  [{tag}] {v.get('attio_name') or v.get('handle')} "
              f"{v.get('attio_email', '')}")
    if not args.yes and input(f"\n{'Block' if args.block else 'Remove'} "
                              f"{len(hits)} thread(s)? [y/N] ").strip().lower() != "y":
        print("Aborted.")
        return 0
    for k in hits:
        if args.block:
            cfg["threads"][k] = {"skipped": True, "reason": "blocked",
                                 "handle": hits[k].get("handle", "")}
        else:
            del cfg["threads"][k]
    save_config(cfg)
    print(f"{'Blocked' if args.block else 'Removed'} {len(hits)} thread(s).")
    return 0


def cmd_reset(args: argparse.Namespace) -> int:
    """Clear saved decisions so `setup` can re-discover from scratch.

      reset            forget all thread decisions (keeps your `me` identity)
      reset --skipped  forget only skipped/declined threads (re-review them)
      reset --all      delete the entire config file (decisions AND `me`)
    """
    if args.all:
        if not args.yes and input(f"Delete entire config {CONFIG_PATH}? [y/N] "
                                  ).strip().lower() != "y":
            print("Aborted.")
            return 0
        if os.path.exists(CONFIG_PATH):
            os.remove(CONFIG_PATH)
        print(f"Deleted {CONFIG_PATH}.")
        return 0

    cfg = load_config()
    threads = cfg.get("threads", {})
    if args.skipped:
        # Only clear user *declines*; keep intentional blocks (self / --block) so
        # they don't resurrect and re-auto-match on the next setup.
        targets = [k for k, v in threads.items()
                   if v.get("skipped") and v.get("reason") not in ("blocked", "self")]
        what = "declined"
    else:
        targets = list(threads)
        what = "all"
    if not targets:
        print("Nothing to reset.")
        return 0
    if not args.yes and input(f"Forget {len(targets)} {what} thread decision(s)? "
                              "[y/N] ").strip().lower() != "y":
        print("Aborted.")
        return 0
    for k in targets:
        del threads[k]
    save_config(cfg)
    print(f"Forgot {len(targets)} {what} thread(s). Run `setup` to re-discover.")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    """Doctor: verify every prerequisite and print PASS/FAIL. Run this first."""
    ok = True

    def check(label: str, passed: bool, detail: str = "") -> None:
        nonlocal ok
        ok = ok and passed
        print(f"  [{'PASS' if passed else 'FAIL'}] {label}" + (f" — {detail}" if detail else ""))

    print("Environment check:\n")

    # 1. Full Disk Access -> chat.db
    try:
        con = sqlite3.connect(f"file:{CHAT_DB}?mode=ro", uri=True)
        n = con.execute("SELECT COUNT(*) FROM message").fetchone()[0]
        con.close()
        check("Full Disk Access (chat.db readable)", True, f"{n} messages")
    except Exception as e:
        check("Full Disk Access (chat.db readable)", False,
              f"{e}; grant FDA to this terminal/interpreter")

    # 2. AddressBook bridge
    try:
        bridge = load_bridge()
        check("Contacts bridge (AddressBook)", len(bridge) > 0,
              f"{len(bridge)} contacts with phone numbers")
    except SystemExit as e:
        check("Contacts bridge (AddressBook)", False, str(e))

    # 3. imessage-exporter
    exe = shutil.which("imessage-exporter")
    check("imessage-exporter on PATH", bool(exe), exe or "brew install imessage-exporter")

    # 4. Attio key + connectivity
    key = os.environ.get("ATTIO_API_KEY", "").strip()
    if not key:
        check("ATTIO_API_KEY available", False,
              f"set ATTIO_API_KEY as an env var or in {DEFAULT_ENV_FILE}")
    else:
        try:
            client = attio_client()
            r = client.post("/objects/people/records/query", json={"limit": 1})
            r.raise_for_status()
            check("Attio API reachable", True, "people query OK")
        except Exception as e:
            check("Attio API reachable", False, str(e))

    print(f"\n{'All checks passed — ready to run setup.' if ok else 'Fix the FAILs above, then re-run check.'}")
    return 0 if ok else 1


# ---------- Cron (launchd) ----------
# macOS's real scheduler is launchd, not crontab. A LaunchAgent runs `sync`
# headlessly on a schedule. IMPORTANT: the *interpreter* the agent runs needs
# its own Full Disk Access grant (launchd jobs don't inherit your terminal's).

CRON_LABEL = "com.imessage-to-attio.sync"
CRON_PLIST = os.path.expanduser(f"~/Library/LaunchAgents/{CRON_LABEL}.plist")
CRON_LOG = os.path.join(APP_HOME, "imessage_sync.log")


def _plist_xml(program_args: list[str], interval_s: int, at: str | None, env_file: str) -> str:
    args_xml = "\n".join(f"      <string>{a}</string>" for a in program_args)
    if at:
        hh, mm = at.split(":")
        schedule = (
            "  <key>StartCalendarInterval</key>\n"
            "  <dict>\n"
            f"    <key>Hour</key><integer>{int(hh)}</integer>\n"
            f"    <key>Minute</key><integer>{int(mm)}</integer>\n"
            "  </dict>"
        )
    else:
        schedule = f"  <key>StartInterval</key><integer>{interval_s}</integer>"
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>{CRON_LABEL}</string>
  <key>ProgramArguments</key>
  <array>
{args_xml}
  </array>
  <key>EnvironmentVariables</key>
  <dict><key>IMESSAGE_TO_ATTIO_ENV_FILE</key><string>{env_file}</string></dict>
{schedule}
  <key>RunAtLoad</key><false/>
  <key>StandardOutPath</key><string>{CRON_LOG}</string>
  <key>StandardErrorPath</key><string>{CRON_LOG}</string>
</dict>
</plist>
"""


def cmd_install_cron(args: argparse.Namespace) -> int:
    if args.auto_discover not in ("off",) + AUTO_LEVELS:
        die("--auto-discover must be off|none|email|name")
    python = os.path.realpath(sys.executable)
    script = os.path.abspath(__file__)
    program_args = [python, script, "sync",
                    "--auto-discover", args.auto_discover,
                    "--backfill-days", str(args.backfill_days)]
    if args.since:
        program_args += ["--since", args.since]
    env_file = os.environ.get("IMESSAGE_TO_ATTIO_ENV_FILE", DEFAULT_ENV_FILE)
    plist = _plist_xml(program_args, args.interval_minutes * 60, args.at, env_file)

    if args.print_only:
        print(plist)
        return 0

    # The cron job reads ATTIO_API_KEY from env_file (NOT from the plist). Seed it
    # from the current process env if absent.
    if not os.path.exists(env_file) or "ATTIO_API_KEY" not in open(env_file).read():
        write_env_file(env_file, {"ATTIO_API_KEY": attio_key()})
        print(f"Wrote {env_file} (mode 600) with ATTIO_API_KEY.")

    os.makedirs(os.path.dirname(CRON_PLIST), exist_ok=True)
    os.makedirs(os.path.dirname(CRON_LOG), exist_ok=True)
    with open(CRON_PLIST, "w") as f:
        f.write(plist)
    subprocess.run(["launchctl", "unload", CRON_PLIST],
                   capture_output=True, text=True)
    res = subprocess.run(["launchctl", "load", CRON_PLIST],
                         capture_output=True, text=True)
    if res.returncode != 0:
        die(f"launchctl load failed: {res.stderr.strip()}")

    when = f"daily at {args.at}" if args.at else f"every {args.interval_minutes} min"
    print(f"Installed LaunchAgent {CRON_LABEL} ({when}, auto-discover={args.auto_discover}).")
    print(f"  plist:    {CRON_PLIST}  (no secret embedded)")
    print(f"  env file: {env_file}  (ATTIO_API_KEY lives here, mode 600)")
    print(f"  log:      {CRON_LOG}")
    print(f"\nIMPORTANT — grant Full Disk Access to the scheduler's interpreter:")
    print(f"  System Settings -> Privacy & Security -> Full Disk Access -> add:")
    print(f"    {python}")
    print("  (launchd jobs do NOT inherit your terminal's FDA.)")
    print(f"\nTest it now without waiting: launchctl start {CRON_LABEL}")
    return 0


def cmd_uninstall_cron(args: argparse.Namespace) -> int:
    subprocess.run(["launchctl", "unload", CRON_PLIST], capture_output=True, text=True)
    if os.path.exists(CRON_PLIST):
        os.remove(CRON_PLIST)
    print(f"Removed LaunchAgent {CRON_LABEL}.")
    return 0


def cmd_cron_status(args: argparse.Namespace) -> int:
    installed = os.path.exists(CRON_PLIST)
    print(f"LaunchAgent installed: {installed}")
    if installed:
        res = subprocess.run(["launchctl", "list"], capture_output=True, text=True)
        line = next((l for l in res.stdout.splitlines() if CRON_LABEL in l), None)
        print(f"  loaded: {bool(line)}")
        if line:
            print(f"  {line.strip()}  (PID/status/label)")
        print(f"  plist: {CRON_PLIST}")
        print(f"  log:   {CRON_LOG}")
    return 0


def main() -> int:
    # Load ~/.imessage-to-attio/.env (or $IMESSAGE_TO_ATTIO_ENV_FILE) before anything reads ATTIO_API_KEY.
    load_dotenv(os.environ.get("IMESSAGE_TO_ATTIO_ENV_FILE", DEFAULT_ENV_FILE))

    ap = argparse.ArgumentParser(description="iMessage -> Attio diarizer (local).")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("setup", help="discover threads + approve matches")
    s.add_argument("--since", help="only threads active on/after YYYY-MM-DD")
    s.add_argument("--min-messages", type=int, default=3)
    s.add_argument("--auto", default="email", choices=AUTO_LEVELS,
                   help="match confidence accepted without review (default: email)")
    s.add_argument("--non-interactive", action="store_true",
                   help="never prompt; below-threshold matches left for a human run")
    s.add_argument("--me-email", action="append",
                   help="your own email(s) — threads matching these are excluded as self")
    s.add_argument("--me-name", action="append",
                   help="your own name(s): excludes self AND labels your messages "
                        "in notes (first value; e.g. 'Jane Smith') instead of 'Me'")
    s.add_argument("--me-phone", action="append", help="your own phone(s) to exclude as self")
    s.set_defaults(func=cmd_setup)

    y = sub.add_parser("sync", help="post diarized notes for approved threads")
    y.add_argument("--dry-run", action="store_true")
    y.add_argument("--since", help="only sync messages on/after YYYY-MM-DD "
                   "(floor for never-synced threads; resumed threads use their watermark)")
    y.add_argument("--backfill-days", type=int, default=0,
                   help="cap history for never-synced threads (0 = full history)")
    y.add_argument("--auto-discover", default="off",
                   choices=("off",) + AUTO_LEVELS,
                   help="auto-add NEW contacts at this confidence before syncing")
    y.add_argument("--min-messages", type=int, default=3,
                   help="min messages for a new thread when --auto-discover is on")
    y.set_defaults(func=cmd_sync)

    l = sub.add_parser("list", help="show configured threads")
    l.set_defaults(func=cmd_list)

    ck = sub.add_parser("check", help="verify prerequisites (run this first)")
    ck.set_defaults(func=cmd_check)

    rm = sub.add_parser("remove", help="delete/undo a thread decision by name/email")
    rm.add_argument("query", help="substring of name/email/handle to remove")
    rm.add_argument("--block", action="store_true",
                    help="mark permanently skipped instead of forgetting")
    rm.add_argument("--yes", action="store_true", help="skip confirmation")
    rm.set_defaults(func=cmd_remove)

    rs = sub.add_parser("reset", help="clear saved decisions (re-discover via setup)")
    rs.add_argument("--skipped", action="store_true",
                    help="only forget skipped/declined threads (re-review them)")
    rs.add_argument("--all", action="store_true",
                    help="delete the entire config including your `me` identity")
    rs.add_argument("--yes", action="store_true", help="skip confirmation")
    rs.set_defaults(func=cmd_reset)

    ic = sub.add_parser("install-cron", help="schedule headless sync via launchd")
    ic.add_argument("--interval-minutes", type=int, default=60,
                    help="run every N minutes (ignored if --at is set)")
    ic.add_argument("--at", help="run daily at HH:MM (24h) instead of an interval")
    ic.add_argument("--auto-discover", default="off",
                    choices=("off",) + AUTO_LEVELS,
                    help="confidence for auto-adding new contacts in the cron run")
    ic.add_argument("--backfill-days", type=int, default=0,
                    help="cap history for never-synced threads (0 = full history)")
    ic.add_argument("--since", help="floor the scheduled sync at YYYY-MM-DD "
                    "(applies to newly auto-discovered threads)")
    ic.add_argument("--print-only", action="store_true",
                    help="print the plist instead of installing")
    ic.set_defaults(func=cmd_install_cron)

    uc = sub.add_parser("uninstall-cron", help="remove the scheduled sync")
    uc.set_defaults(func=cmd_uninstall_cron)

    cs = sub.add_parser("cron-status", help="show scheduled sync status")
    cs.set_defaults(func=cmd_cron_status)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
