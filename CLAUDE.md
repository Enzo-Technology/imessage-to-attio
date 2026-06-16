# CLAUDE.md — operating imessage-to-attio

Instructions for a coding agent (Claude Code or similar) asked to set up, run, or
debug this tool on the user's Mac. Read this before touching anything.

## What this is
A single local Python script (`imessage_to_attio.py`) that diarizes the user's
iMessage threads with **business contacts** into Attio person notes. It is
read-only on the user's messages/contacts and only posts text for contacts the
user approved. No server, no state outside `~/.imessage-to-attio/`.

## Mental model (so you can reason about failures)
Four stages, each independently checkable:
1. **Discovery** — reads `~/Library/Messages/chat.db` (read-only) for per-contact
   phone handles, message counts, last-activity. Needs Full Disk Access (FDA).
2. **Bridge** — reads the macOS AddressBook sqlite to map phone → name + email.
   This is the join: iMessage has phones, Attio has emails; Contacts has both.
3. **Match** — fetches all Attio people once (paginated) and matches locally. Only
   three signals are trusted, and only when they resolve to exactly one person: a
   unique email, a unique phone, or an exact full name. Shared/ambiguous/
   first-name-only → no match (skipped, never guessed). "Business contact" ≡
   "resolves to an Attio person."
4. **Sync** — runs `imessage-exporter` (text), parses turns, posts one markdown
   note per contact per CLOSED calendar day via `POST /v2/notes`, advancing a
   per-thread watermark after each post (idempotent).

## First move: always run `check`
```
python3 imessage_to_attio.py check
```
Prints PASS/FAIL for FDA, the Contacts bridge, `imessage-exporter`, and Attio
connectivity. Fix FAILs before anything else:
- FDA FAIL → System Settings → Privacy & Security → Full Disk Access → add the
  terminal app (and, for cron, the **interpreter** path) → reopen it.
- `imessage-exporter` FAIL → `brew install imessage-exporter`.
- Attio FAIL → `ATTIO_API_KEY` missing/invalid; set env or
  `~/.imessage-to-attio/.env`, scope `note:read-write`. (Reads can pass while note
  writes 403 — the key needs the notes scope to post.)

## Configuration & secrets
- `ATTIO_API_KEY` resolves from the process env, then `~/.imessage-to-attio/.env`
  (`KEY=VALUE`), then `$IMESSAGE_TO_ATTIO_ENV_FILE`. Never print or commit it.
- Decisions live in `~/.imessage-to-attio/imessage_sync.json` (`threads` +
  auto-detected `me` identity). Safe to inspect.

## Playbook: set up unattended sync
1. `python3 imessage_to_attio.py check` → resolve all FAILs.
2. `python3 imessage_to_attio.py setup --since 2025-01-01`
   — the user approves matches once (interactive). Identity (self-exclusion + the
   note label for their own messages) is auto-detected; `--me-name "Full Name"`
   overrides the label.
3. `python3 imessage_to_attio.py sync --dry-run` — show what would post; get the
   user's confirmation before any real write.
4. `python3 imessage_to_attio.py sync` — first real backfill.
5. `python3 imessage_to_attio.py install-cron --at 08:00 --auto-discover email`
   — schedule it. Then **tell the user** to grant FDA to the interpreter path the
   command prints (launchd jobs don't inherit terminal FDA), and verify with
   `launchctl start com.imessage-to-attio.sync` + the `~/.imessage-to-attio/imessage_sync.log`.

## Hard rules
- Never post without a `--dry-run` confirmation on the first run.
- Never write the API key into the LaunchAgent plist — the script reads it from
  the env file; `install-cron` already does the right thing.
- Never loosen matching to "rescue" a no-match — surface it; don't guess identity.
- If `check` can't get FDA, stop and ask the user to grant it; don't work around TCC.

## Command reference
- `check` — verify prerequisites.
- `setup [--since YYYY-MM-DD] [--min-messages N] [--auto {none,email,name}]
  [--non-interactive] [--me-email E] [--me-name N] [--me-phone P]`
- `sync [--dry-run] [--since YYYY-MM-DD] [--backfill-days N]
  [--auto-discover {off,none,email,name}]`
- `list` — show configured threads.
- `remove <query> [--block]` — undo a match (`--block` = never re-match).
- `reset [--skipped] [--all]` — clear decisions (`--skipped` keeps intentional blocks).
- `install-cron [--at HH:MM | --interval-minutes N] [--auto-discover ...]
  [--since ...] [--print-only]`, `cron-status`, `uninstall-cron`.
