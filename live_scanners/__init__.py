"""Separate live scanners for v8.8.1 and v8.11.

Each version always scores on every new closed 1-minute bar, runs that
version's `run()` unchanged, and relays only newly appeared identities.
No Slack post when that version has nothing new.

v8.8.1 is tagged OOS v8.8 plus look-ahead fixes LA1/LA2.
v8.11 is v8.10 (dual-confirm + 90-minute sw1 staleness) plus the same
look-ahead fixes.

    python -m live_scanners.v881
    python -m live_scanners.v811

Relay: stdout + JSONL. Copy `.env.example` to `.env` and set
`SLACK_WEBHOOK_URL` for Slack. See `live_scanners/README.md` for Cursor/VS Code.
"""
