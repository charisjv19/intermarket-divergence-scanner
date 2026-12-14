"""Poll ProjectX and emit new signals for a frozen live scanner version.

Each live process always scores its version on every new closed 1-minute
bar. Slack/webhook fires only when that version has a new identity — never
a "no alert" post.

Loop: bar close → wait 1s → incremental pull of that close → score → Slack
if new. A poll that overruns the next minute catch-up re-polls immediately
(stdout only; Slack still new-identity-only).

Scanner detection logic stays frozen per version. Live versions:
v8.8.1 (tagged OOS v8.8 + LA1/LA2) and v8.11 (v8.10 dual-confirm + LA1/LA2).
"""

from __future__ import annotations

import argparse
import importlib
import io
import json
import os
import sys
import time
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

import pandas as pd

from live_scanners.feed import DEFAULT_LOOKBACK_HOURS, snapshot
from live_scanners.relay import (
    append_csv,
    append_jsonl,
    artifacts_csv_path,
    identity_str,
    post_webhook,
    relay,
    row_to_payload,
    send_restart_notice,
    send_test_webhook,
    webhook_urls_from_env,
)
from backtesting_toolkit import projectx_historical_pull as px

UTC = timezone.utc
# Live copies of each scanner live next to this file (live_scanners/).
# The originals are in scanner_versions/; live_scanners/tests/test_live_copies.py keeps them identical.
LIVE_DIR = Path(__file__).resolve().parent
REPO_ROOT = LIVE_DIR.parent

# Close loop: wait this long after the 1-minute close, then pull that bar.
DEFAULT_EXTRA_CLOSE_SEC = 1.0
# retrieveBars socket timeout for live polls (historical pull keeps 30s).
LIVE_FETCH_TIMEOUT_SEC = 20.0
# Permanent alert log (outside live_scanners/state/). LIVE_SIGNALS_DIR in .env
# overrides it; otherwise it is the gitignored live_signals/ folder in the repo.
DEFAULT_ARTIFACTS_DIR = REPO_ROOT / "live_signals"

VERSIONS = {
    "v8.8.1": {
        "module": "smt_scanner_v8_8_1",
        "levels_source": "scanner_v881",
    },
    "v8.11": {
        "module": "smt_scanner_v8_11",
        "levels_source": "scanner_v811",
    },
}


def load_local_env(root: Optional[Path] = None) -> Optional[Path]:
    """Load repo-root .env if present. Existing process env wins."""
    try:
        from dotenv import load_dotenv
    except ImportError:
        return None
    path = Path(root or REPO_ROOT) / ".env"
    if not path.is_file():
        return None
    load_dotenv(path, override=False)
    return path


def merge_webhook_urls(cli_urls: Optional[list[str]] = None) -> list[str]:
    urls = list(webhook_urls_from_env())
    for raw in cli_urls or []:
        value = (raw or "").strip()
        if value and value not in urls:
            urls.append(value)
    return urls


def normalize_version(raw: str) -> str:
    key = str(raw).strip().lower().replace(" ", "")
    aliases = {
        "8.8.1": "v8.8.1",
        "v8.8.1": "v8.8.1",
        "v881": "v8.8.1",
        "881": "v8.8.1",
        "8.11": "v8.11",
        "v8.11": "v8.11",
        "v811": "v8.11",
        "811": "v8.11",
    }
    if key not in aliases:
        raise ValueError(f"unsupported scanner version {raw!r}; use v8.8.1 or v8.11")
    return aliases[key]


def load_scanner(version: str):
    spec = VERSIONS[normalize_version(version)]
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    # Load the live copy in live_scanners/, not the root original.
    return importlib.import_module(f"live_scanners.{spec['module']}")


def load_seen(path: Path) -> set[str]:
    path = Path(path)
    if not path.exists():
        return set()
    data = json.loads(path.read_text())
    if isinstance(data, list):
        return set(str(x) for x in data)
    if isinstance(data, dict):
        return set(str(x) for x in data.get("identities", []))
    return set()


def save_seen(path: Path, keys: set[str]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(sorted(keys), indent=2) + "\n")
    tmp.replace(path)


def attach_levels(signals: pd.DataFrame, version: str) -> pd.DataFrame:
    spec = VERSIONS[normalize_version(version)]
    out = signals.copy()
    out["levels_source"] = spec["levels_source"]
    return out


def run_scanner(scanner, es_path: Path, nq_path: Path) -> pd.DataFrame:
    buf = io.StringIO()
    with redirect_stdout(buf):
        result = scanner.run(str(es_path), str(nq_path))
    signals = result[0] if isinstance(result, tuple) else result
    if signals is None:
        return pd.DataFrame()
    return signals


def new_rows(signals: pd.DataFrame, seen: set[str]) -> pd.DataFrame:
    if signals is None or signals.empty:
        return pd.DataFrame()
    keys = [identity_str(row) for _, row in signals.iterrows()]
    mask = [key not in seen for key in keys]
    return signals.loc[mask].copy()


def live_client(**kwargs) -> px.ProjectXClient:
    kwargs.setdefault("request_timeout", LIVE_FETCH_TIMEOUT_SEC)
    return px.ProjectXClient(**kwargs)


def seconds_until_next_close(
    now: Optional[datetime] = None, extra_sec: float = DEFAULT_EXTRA_CLOSE_SEC
) -> float:
    current = now or datetime.now(tz=UTC)
    nxt = current.replace(second=0, microsecond=0) + timedelta(minutes=1)
    wait = (nxt - current).total_seconds() + extra_sec
    return max(1.0, wait)


def last_closed_minute(now: Optional[datetime] = None) -> datetime:
    """Timestamp of the 1-minute bar that has already closed (UTC, second=0)."""
    current = now or datetime.now(tz=UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    else:
        current = current.astimezone(UTC)
    floored = current.replace(second=0, microsecond=0)
    return floored - timedelta(minutes=1)


def poll_is_behind(last_bar_utc: Optional[str], now: Optional[datetime] = None) -> bool:
    """True when the snapshot's last bar is older than the latest closed minute."""
    if not last_bar_utc:
        return True
    last = pd.Timestamp(last_bar_utc)
    if last.tzinfo is None:
        last = last.tz_localize(UTC)
    else:
        last = last.tz_convert(UTC)
    expected = pd.Timestamp(last_closed_minute(now))
    return last < expected


def sleep_seconds_after_poll(
    *,
    last_bar_utc: Optional[str],
    previous_last_bar_utc: Optional[str],
    skipped: bool,
    extra_sec: float = DEFAULT_EXTRA_CLOSE_SEC,
    now: Optional[datetime] = None,
) -> Optional[float]:
    """Seconds to wait before the next poll.

    None means catch-up immediately: this poll advanced last_bar but is still
    behind the latest closed minute. Unchanged last_bar waits until the next
    close so a missing API bar cannot spin.
    """
    advanced = last_bar_utc is not None and last_bar_utc != previous_last_bar_utc
    if not skipped and advanced and poll_is_behind(last_bar_utc, now):
        return None
    return seconds_until_next_close(now, extra_sec=extra_sec)


def default_paths(version: str, *, root: Optional[Path] = None) -> dict[str, Path]:
    version = normalize_version(version)
    root = Path(root) if root is not None else REPO_ROOT
    slug = version.replace(".", "")
    return {
        "bars_dir": root / "live_scanners" / "bars" / slug,
        "state_path": root / "live_scanners" / "state" / f"{slug}_seen.json",
        "jsonl_path": root / "live_scanners" / "state" / f"{slug}_alerts.jsonl",
    }


def signals_dir(env: Optional[dict[str, str]] = None) -> Path:
    """LIVE_SIGNALS_DIR (relative paths are under the repo root), else DEFAULT_ARTIFACTS_DIR."""
    src = env if env is not None else os.environ
    raw = (src.get("LIVE_SIGNALS_DIR") or "").strip()
    if not raw:
        return DEFAULT_ARTIFACTS_DIR
    path = Path(os.path.expandvars(os.path.expanduser(raw)))
    return path if path.is_absolute() else REPO_ROOT / path


def default_artifacts_jsonl(version: str, env: Optional[dict[str, str]] = None) -> Path:
    slug = normalize_version(version).replace(".", "")
    return signals_dir(env) / f"{slug}_alerts.jsonl"


def resolve_artifacts_jsonl(
    cli_value: Optional[str],
    *,
    version: str,
    env: Optional[dict[str, str]] = None,
) -> Path:
    """CLI --artifacts-jsonl, else <LIVE_SIGNALS_DIR or repo live_signals/>/<version>_alerts.jsonl."""
    if cli_value:
        return Path(cli_value)
    return default_artifacts_jsonl(version, env=env)


def process_once(
    version: str,
    *,
    client: Optional[px.ProjectXClient] = None,
    scanner=None,
    paths: Optional[dict[str, Path]] = None,
    lookback_hours: float = DEFAULT_LOOKBACK_HOURS,
    seed_seen: bool = True,
    webhook_urls: Optional[list[str]] = None,
    es_contract: Optional[str] = None,
    nq_contract: Optional[str] = None,
    contracts: Optional[dict[str, str]] = None,
    last_bar_utc: Optional[str] = None,
    echo: bool = True,
    artifacts_jsonl: Optional[Path] = None,
) -> dict[str, Any]:
    """One poll: snapshot → scan → seed or relay new identities.

    Webhook/Slack is invoked only for `outgoing` rows (new identities). A
    version that has nothing new this bar is scored but does not post.
    """
    version = normalize_version(version)
    paths = paths or default_paths(version)
    scanner = scanner or load_scanner(version)
    client = client or live_client()
    meta = snapshot(
        client,
        bars_dir=paths["bars_dir"],
        lookback_hours=lookback_hours,
        es_contract=es_contract,
        nq_contract=nq_contract,
        contracts=contracts,
    )
    current_last = meta.get("last_bar_utc")
    if last_bar_utc and current_last == last_bar_utc:
        return {
            "version": version,
            "skipped": True,
            "reason": "no_new_bar",
            "last_bar_utc": current_last,
            "n_signals": None,
            "n_new": 0,
            "seeded": False,
            "contracts": {"ES": meta["es_contract"], "NQ": meta["nq_contract"]},
        }

    raw = run_scanner(scanner, meta["es_path"], meta["nq_path"])
    signals = attach_levels(raw, version) if not raw.empty else raw
    seen = load_seen(paths["state_path"])
    seeded = False
    outgoing = pd.DataFrame()
    if not seen and seed_seen:
        seen = {identity_str(row) for _, row in signals.iterrows()} if not signals.empty else set()
        save_seen(paths["state_path"], seen)
        seeded = True
    else:
        outgoing = new_rows(signals, seen)
        for _, row in outgoing.iterrows():
            payload = row_to_payload(row, version=version)
            # Save first, then mark seen, then Slack: a Slack outage must never
            # keep a signal out of the permanent log or re-log it every retry.
            if artifacts_jsonl is not None:
                append_jsonl(artifacts_jsonl, payload)
                append_csv(artifacts_csv_path(artifacts_jsonl), payload)
            relay(payload, jsonl_path=paths["jsonl_path"], webhook_urls=[], echo=echo)
            seen.add(identity_str(row))
            save_seen(paths["state_path"], seen)
            for url in webhook_urls or []:
                try:
                    post_webhook(url, payload)
                except Exception as exc:
                    print(
                        f"{version} Slack post FAILED for {payload['identity']} "
                        f"(signal is saved to the logs): {exc}",
                        flush=True,
                    )
        save_seen(paths["state_path"], seen)

    return {
        "version": version,
        "skipped": False,
        "reason": "seeded" if seeded else "scanned",
        "last_bar_utc": current_last,
        "n_signals": 0 if signals is None or signals.empty else int(len(signals)),
        "n_new": 0 if outgoing.empty else int(len(outgoing)),
        "seeded": seeded,
        "es_bars": meta["es_bars"],
        "nq_bars": meta["nq_bars"],
        "contracts": {"ES": meta["es_contract"], "NQ": meta["nq_contract"]},
    }


def loop(
    version: str,
    *,
    once: bool = False,
    seed_seen: bool = True,
    lookback_hours: float = DEFAULT_LOOKBACK_HOURS,
    extra_close_sec: float = DEFAULT_EXTRA_CLOSE_SEC,
    webhook_urls: Optional[list[str]] = None,
    es_contract: Optional[str] = None,
    nq_contract: Optional[str] = None,
    artifacts_jsonl: Optional[Path] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    client: Optional[px.ProjectXClient] = None,
    scanner=None,
    paths: Optional[dict[str, Path]] = None,
    max_polls: Optional[int] = None,
    now_fn: Callable[[], datetime] = lambda: datetime.now(tz=UTC),
) -> None:
    version = normalize_version(version)
    webhook_urls = webhook_urls if webhook_urls is not None else webhook_urls_from_env()
    client = client or live_client()
    scanner = scanner or load_scanner(version)
    paths = paths or default_paths(version)
    contracts = resolve_contracts_once(
        client, es_contract=es_contract, nq_contract=nq_contract
    )
    sw1_note = ""
    if version == "v8.11":
        sw1_note = (
            f"  sw1_staleness={getattr(scanner, 'SW1_STALENESS_MINS', '?')}min"
        )
    print(
        f"{version} live scanner  MES={contracts['ES']}  MNQ={contracts['NQ']}  "
        f"lookback={lookback_hours:g}h  extra_close={extra_close_sec:g}s  "
        f"fetch_timeout={getattr(client, 'request_timeout', LIVE_FETCH_TIMEOUT_SEC)}s  "
        f"webhooks={len(webhook_urls)}{sw1_note}",
        flush=True,
    )
    try:
        send_restart_notice(version, webhook_urls)
    except Exception as exc:
        # Slack being unreachable at boot must not stop the scanner.
        print(f"{version} restart notice to Slack FAILED: {exc}", flush=True)
    last_bar = None
    polls = 0
    while True:
        try:
            summary = process_once(
                version,
                client=client,
                scanner=scanner,
                paths=paths,
                lookback_hours=lookback_hours,
                seed_seen=seed_seen,
                webhook_urls=webhook_urls,
                contracts=contracts,
                last_bar_utc=last_bar,
                artifacts_jsonl=artifacts_jsonl,
            )
        except Exception as exc:
            print(f"{version} poll error: {exc}", flush=True)
            if once:
                raise
            sleep_fn(30.0)
            continue
        previous_last = last_bar
        last_bar = summary.get("last_bar_utc")
        polls += 1
        print(
            f"{version} poll={polls} last={last_bar} bars={summary.get('es_bars')}/"
            f"{summary.get('nq_bars')} signals={summary.get('n_signals')} "
            f"new={summary.get('n_new')} {summary.get('reason')}",
            flush=True,
        )
        if once or (max_polls is not None and polls >= max_polls):
            return
        wait = sleep_seconds_after_poll(
            last_bar_utc=last_bar,
            previous_last_bar_utc=previous_last,
            skipped=bool(summary.get("skipped")),
            extra_sec=extra_close_sec,
            now=now_fn(),
        )
        if wait is None:
            print(
                f"{version} catch-up re-poll (last={last_bar} behind closed minute)",
                flush=True,
            )
            continue
        sleep_fn(wait)


def resolve_contracts_once(
    client: px.ProjectXClient,
    *,
    es_contract: Optional[str] = None,
    nq_contract: Optional[str] = None,
) -> dict[str, str]:
    from live_scanners.feed import resolve_front_month

    return resolve_front_month(client, es_contract=es_contract, nq_contract=nq_contract)


def build_parser(version: Optional[str] = None) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Live SMT scanner: ProjectX closed 1m bars → frozen version signals."
    )
    parser.add_argument(
        "--version",
        default=version,
        help="v8.8.1 or v8.11 (or python -m live_scanners.v881 / live_scanners.v811)",
    )
    parser.add_argument("--once", action="store_true", help="One poll then exit")
    parser.add_argument(
        "--alert-existing",
        action="store_true",
        help="Do not seed; relay every identity not already in the seen file",
    )
    parser.add_argument("--lookback-hours", type=float, default=DEFAULT_LOOKBACK_HOURS)
    parser.add_argument(
        "--extra-close-sec",
        type=float,
        default=DEFAULT_EXTRA_CLOSE_SEC,
        help="Seconds to wait after the 1-minute close before pulling (default 1)",
    )
    parser.add_argument("--es-contract", default=None)
    parser.add_argument("--nq-contract", default=None)
    parser.add_argument("--webhook-url", action="append", default=None)
    parser.add_argument(
        "--test-webhook",
        action="store_true",
        help="Post one test message to Slack/webhook and exit (no market poll)",
    )
    parser.add_argument(
        "--artifacts-jsonl",
        default=None,
        help=(
            "Also append alerts here (JSONL + sidecar CSV). "
            "Default: <LIVE_SIGNALS_DIR>/<version>_alerts.jsonl, "
            "else live_signals/<version>_alerts.jsonl in the repo"
        ),
    )
    return parser


def main(argv: Optional[list[str]] = None, *, version: Optional[str] = None) -> int:
    load_local_env()
    parser = build_parser(version=version)
    args = parser.parse_args(argv)
    if not args.version:
        parser.error("--version is required")
    webhook_urls = merge_webhook_urls(args.webhook_url)
    if args.test_webhook:
        send_test_webhook(normalize_version(args.version), webhook_urls)
        return 0
    artifacts = resolve_artifacts_jsonl(args.artifacts_jsonl, version=args.version)
    loop(
        args.version,
        once=args.once,
        seed_seen=not args.alert_existing,
        lookback_hours=args.lookback_hours,
        extra_close_sec=args.extra_close_sec,
        webhook_urls=webhook_urls,
        es_contract=args.es_contract,
        nq_contract=args.nq_contract,
        artifacts_jsonl=artifacts,
    )
    return 0
