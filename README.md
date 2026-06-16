# imessage-to-attio

Turn your Mac's iMessage conversations with business contacts into dated notes on
the matching [Attio](https://attio.com) person records — automatically, on a
schedule, all locally.

It runs entirely on your machine and is **read-only** on your messages and
contacts. The only thing that ever leaves your Mac is the diarized text of the
contacts **you explicitly approve**, posted to **your own** Attio workspace.

```
chat.db (your messages)
   └─ macOS Contacts  (phone → name + email)   ← the bridge
        └─ Attio people (match by email / phone / name)
             └─ POST /v2/notes   (one markdown note per contact per day)
```

Why the Contacts bridge: iMessage knows phone numbers, Attio knows email
addresses — they never meet directly. Your local Contacts card carries both, so
it's the join. A contact counts as "business" only if it resolves, unambiguously,
to a person already in your Attio workspace; everyone else is silently skipped.

## Run it with Claude Code

This repo ships a `CLAUDE.md`, so the easiest path is to open the folder in
[Claude Code](https://claude.com/claude-code) and say:

> set this up

It will check the prerequisites, walk you through approving contacts, do a dry
run, and offer to schedule it.

## Prerequisites

1. **Full Disk Access** for the terminal you run this in (to read
   `~/Library/Messages/chat.db` and your Contacts). System Settings → Privacy &
   Security → Full Disk Access → add your terminal → **quit and reopen it**.
2. **[`imessage-exporter`](https://github.com/ReagentX/imessage-exporter)** — a
   robust, offline iMessage reader: `brew install imessage-exporter`.
3. **An Attio API key** with the **`note:read-write`** scope (Attio → Settings →
   Developers → API keys). Provide it as `ATTIO_API_KEY` via an env export or a
   `~/.imessage-to-attio/.env` file (`ATTIO_API_KEY=...`).
4. **Python 3.10+** with `httpx`: `pip install -r requirements.txt`.

## Usage

```bash
python3 imessage_to_attio.py check          # verify all prerequisites first
python3 imessage_to_attio.py setup --since 2025-01-01   # pick contacts to sync
python3 imessage_to_attio.py sync --dry-run # preview — writes nothing
python3 imessage_to_attio.py sync           # post for real
python3 imessage_to_attio.py list           # show configured threads
python3 imessage_to_attio.py remove "jane"  # undo a match
```

`setup` auto-detects **you** (from the iMessage account on your threads) so it
excludes you-talking-to-yourself and labels your own messages with your name.
Override with `--me-name "Your Name"` / `--me-email you@example.com`.

### Matching is conservative by design
A thread is only matched when it resolves to **exactly one** Attio person via a
**unique email**, a **unique phone**, or an **exact full name**. Shared
emails/phones, ambiguous names, and first-name-only resemblances are skipped —
the tool never guesses someone's identity.

| `--auto` level | auto-approves without review            |
|----------------|-----------------------------------------|
| `none`         | nothing — review every match            |
| `email`        | unique email/phone matches only         |
| `name`         | unique email/phone **and** exact name   |

### Run on a schedule (macOS launchd)
```bash
python3 imessage_to_attio.py install-cron --at 08:00 --auto-discover email
python3 imessage_to_attio.py cron-status
python3 imessage_to_attio.py uninstall-cron
```
The schedule reads the key from `~/.imessage-to-attio/.env` — **no secret is
written into the LaunchAgent**. Note: a launchd job does *not* inherit your
terminal's Full Disk Access — grant FDA to the **interpreter** path that
`install-cron` prints.

## What gets written to Attio
One markdown note per contact per calendar day, titled
`iMessage — <Name> — <YYYY-MM-DD>`:
```
**14:02 Your Name:** are we still on for thursday?

**14:05 Jane Doe:** yep, 3pm works
```
Only **fully-closed days** are posted (the current day is held until it ends), and
each thread keeps a watermark persisted after every post — so re-runs are
idempotent: an active thread on an hourly schedule still produces exactly one note
per day, and a failure mid-run never re-posts days already done.

## Files it creates (all under `~/.imessage-to-attio/`)
- `imessage_sync.json` — your approve/skip decisions + per-thread watermarks
- `.env` — `ATTIO_API_KEY` (mode 600), if you let `install-cron` seed it
- `imessage_sync.log` — cron run log

## Troubleshooting
- **`403 Forbidden` on note creation** — your API key lacks the `note:read-write`
  scope. (Reads can succeed while writes 403, so `check` passing isn't a guarantee
  of write access.)
- **`check` says FDA FAIL** — grant Full Disk Access to the terminal (and, for
  cron, the interpreter path), then fully quit & reopen it.
- **A wrong contact matched** — `remove "<name>"`, or `remove "<name>" --block` to
  never re-match it.
- **Start over** — `reset` (forget decisions), `reset --skipped` (re-review past
  declines, keeping intentional blocks), `reset --all` (wipe everything).

## Privacy & security
- iMessage and Contacts are opened **read-only** (`mode=ro`).
- Group chats and contacts not in your Attio workspace are skipped.
- `imessage-exporter` is offline by design (it links no networking libraries); the
  only network calls this tool makes are to the Attio API, with your key.
- The API key lives in one `~/.imessage-to-attio/.env` file (mode 600), never in
  the scheduled job.

## Credits
Message decoding is done by
**[`imessage-exporter`](https://github.com/ReagentX/imessage-exporter)** by
[ReagentX](https://github.com/ReagentX) (Christopher Sardegna) — a robust, offline
Rust tool that handles Apple's `typedstream`/`attributedBody` format across macOS
versions. This project shells out to it; huge thanks for the heavy lifting.
`imessage-exporter` is licensed GPL-3.0; it is invoked as a separate binary, not
linked or redistributed here.

## License
MIT — see [LICENSE](LICENSE).

