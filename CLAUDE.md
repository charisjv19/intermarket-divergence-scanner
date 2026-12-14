# CLAUDE.md

ES/NQ intermarket-divergence (SMT) + FVG scanner: a research record **and**
a live system that alerts against a funded account. Correctness and honest
evaluation beat impressive in-sample numbers.

The project rules live in `.cursor/rules/*.mdc` and are the single source of
truth (Cursor reads them too). They are imported below; do not copy their
content into this file. If a rule changes, edit the `.mdc`.

## Rules that always apply

@.cursor/rules/project-overview.mdc
@.cursor/rules/methodological-guardrails.mdc
@.cursor/rules/repo-conventions.mdc
@.cursor/rules/scanner-structural-correctness.mdc
@.cursor/rules/live-scanner-notes.mdc

## Read before touching these areas

| Working on | Read first |
| --- | --- |
| Any scanner file (`scanner_versions/smt_scanner_v*.py`, `live_scanners/smt_scanner_v*.py`) | `.cursor/rules/v8_8-audit-scope.mdc` |
| ProjectX / TopstepX API, bar pulls, contracts, dashboard | `.cursor/rules/environment-and-api.mdc` |
| `backtesting_toolkit/simulate_fills.py` or any fill-simulated report | `.cursor/rules/backtest-fill-simulator.mdc` |
| `backtesting_toolkit/compare_versions.py`, `review_these.csv` | `.cursor/rules/backtest-compare-versions.mdc` |
| v8.7 reconstruction, v8.7 vs v8.8 categories | `.cursor/rules/backtest-v87-reconstruct.mdc` |

Key points from those (the files are authoritative):
- Never use `project-x-py` (uvloop, breaks on Windows); raw `requests` only.
  `retrieveBars` with `live: False`. Confirm the current front-month contract.
- Every fill-simulator / compare-versions report must disclose the three known
  gaps: partial exits, concurrent-trade limits, 5m-opposing-SMT blocking.
- No threshold changes to improve historical results without flagging first.
  Frozen OOS/live versions get bug fixes only.

## Live scanners (current state)

- Live versions: **v8.8.1** and **v8.11** only (v8.7, v8.8, v8.10 retired from
  live; originals stay in `scanner_versions/`). `live-scanner-notes.mdc` still
  names the old files; its rule applies to the current live files
  `live_scanners/smt_scanner_v8_8_1.py` and `live_scanners/smt_scanner_v8_11.py`.
- Live copies must be byte-identical to `scanner_versions/` originals
  (`live_scanners/tests/test_live_copies.py`). Change the original, then re-copy.
- Runner: `live_scanners/runner.py`; entry points `python -m live_scanners.v881`
  / `python -m live_scanners.v811`. `--test-webhook` posts a Slack test and exits;
  `--once` runs one poll (also sends the restart ping).
- Optional 24/7 mode: NSSM Windows services built by
  `live_scanners/install_services.ps1` (run elevated; `-Start`, `-Remove`,
  `-V881ServiceName` / `-V811ServiceName`, defaults `SMTScanner_v881` /
  `SMTScanner_v811`). LocalSystem, delayed auto-start, restart 10s after exit.
  Changing service settings means re-running that script.
- Settings: repo-root `.env` (gitignored; every key documented in
  `.env.example`), loaded by the runner itself, not stored in the services.
  Never print or commit its values.
- Service stdout/stderr: `live_scanners/logs/<service>.log` (rotated at service start once over 10 MB; online rotation is off because
  it makes NSSM 2.24 hang in Stop Pending).
- Permanent signal log (never delete): `<LIVE_SIGNALS_DIR>/<v881|v811>_alerts.jsonl`
  and `.csv`; `LIVE_SIGNALS_DIR` defaults to the gitignored `live_signals/` in
  the repo root. Working state in `live_scanners/state/` and
  `live_scanners/bars/` (gitignored). Deleting a `*_seen.json` re-seeds
  silently on next start.
- Order per new signal: permanent log → state log + mark seen → Slack. A Slack
  failure is logged ("Slack post FAILED") and never blocks saving.
- After changing live code, restart any running services (`nssm restart <name>`,
  elevated) or they keep running the old code.

## Working in this repo

- Keep tracked files machine-independent: no absolute paths, usernames or
  personal folders. Machine-specific values go in `.env` (add the key to
  `.env.example` with a placeholder) or in `CLAUDE.local.md` (gitignored).
- Use the repo venv (`.venv\Scripts\python.exe` on Windows). Run tests with
  unittest, e.g. `python -m unittest discover -s live_scanners/tests -t .`
  and `python -m unittest tests.test_lookahead_fixes`.
- Never commit to `main`; work on branches. Small, targeted diffs.
