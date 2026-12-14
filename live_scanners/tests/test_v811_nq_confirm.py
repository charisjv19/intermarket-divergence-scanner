"""v8.11 dual-confirm: NQ-confirm can fire when ES-confirm already exists."""

from __future__ import annotations

import io
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import pandas as pd

from live_scanners import smt_scanner_v8_8_1 as v881
from live_scanners import smt_scanner_v8_11 as v811


ROOT = Path(__file__).resolve().parents[2]
LIVE_DIR = ROOT / "live_scanners"
ES_BARS = LIVE_DIR / "bars" / "v88" / "MES.csv"
NQ_BARS = LIVE_DIR / "bars" / "v88" / "MNQ.csv"


def _run(mod, es_path: Path, nq_path: Path) -> pd.DataFrame:
    buf = io.StringIO()
    with redirect_stdout(buf):
        result = mod.run(str(es_path), str(nq_path))
    frame = result[0] if isinstance(result, tuple) else result
    return frame if frame is not None else pd.DataFrame()


def _identities(frame: pd.DataFrame) -> set[str]:
    if frame is None or frame.empty:
        return set()
    out = set()
    for _, row in frame.iterrows():
        sw2 = pd.to_datetime(row["sw2_conf_time"], utc=True)
        out.add(f"{row['date']}|{sw2.isoformat()}|{row['direction']}|{row['instrument']}")
    return out


class TestV811DualConfirm(unittest.TestCase):
    def test_v881_still_exclusive(self):
        src = (LIVE_DIR / "smt_scanner_v8_8_1.py").read_text(encoding="utf-8")
        self.assertIn(
            "_last_smt_long_nq = None if _last_smt_long_es else detect_smt_v86",
            src,
        )
        src811 = (LIVE_DIR / "smt_scanner_v8_11.py").read_text(encoding="utf-8")
        self.assertNotIn("None if _last_smt_long_es else", src811)

    def test_morning_0914_nq_confirm_emits_when_es_confirm_exists(self):
        if not ES_BARS.is_file() or not NQ_BARS.is_file():
            self.skipTest("cached live bars not present")
        v881_out = _run(v881, ES_BARS, NQ_BARS)
        v811_out = _run(v811, ES_BARS, NQ_BARS)
        v881_ids = _identities(v881_out)
        v811_ids = _identities(v811_out)
        es_id = "2026-10-05|2026-10-05T13:24:00+00:00|LONG|ES"
        nq_id = "2026-10-05|2026-10-05T13:24:00+00:00|LONG|NQ"
        self.assertIn(es_id, v881_ids)
        self.assertNotIn(nq_id, v881_ids)
        self.assertIn(es_id, v811_ids)
        self.assertIn(nq_id, v811_ids)
        nq_rows = v811_out[
            (v811_out["instrument"] == "NQ")
            & (v811_out["direction"] == "LONG")
            & (pd.to_datetime(v811_out["sw2_conf_time"], utc=True) == pd.Timestamp("2026-10-05T13:24:00+00:00"))
        ]
        self.assertGreaterEqual(len(nq_rows), 1)
        alts = str(nq_rows.iloc[0]["alt_sw1_times"])
        primary = str(nq_rows.iloc[0]["nq_sw1_time"])
        self.assertTrue(
            "09:14" in alts or "09:14" in primary,
            f"09:14 missing from NQ sw1 primary={primary!r} alts={alts!r}",
        )


if __name__ == "__main__":
    unittest.main()
