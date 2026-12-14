"""v8.8.1 / v8.11 look-ahead fixes.

LA2: the 15m macro bias and 5m SMT confluence may only read 15m / 5m bars
that have fully closed by the decision time. Bars are left-labelled (the
13:30 15m bar covers 13:30-13:44), so `et < decision` would include the
still-forming bar. v8.8 and v8.10 keep the old behaviour (frozen / base).

LA1 (FVG_AFTER_SMT clocked at the FVG's third bar) lives inside run(); it is
checked on real output by the invariant helper below, which the backtest
re-run applies to every FVG_AFTER_SMT row.
"""
import importlib
import unittest

import numpy as np
import pandas as pd

NEW = ['scanner_versions.smt_scanner_v8_8_1', 'scanner_versions.smt_scanner_v8_11']
OLD = ['scanner_versions.smt_scanner_v8_8', 'scanner_versions.smt_scanner_v8_10']
ET = 'America/New_York'


class _Stop(Exception):
    pass


def _bars(freq_min, start, n):
    et = pd.date_range(start, periods=n, freq=f'{freq_min}min', tz=ET)
    px = 100 + np.arange(n, dtype=float)
    return pd.DataFrame({'time': et.tz_convert('UTC'), 'open': px, 'high': px + 1,
                         'low': px - 1, 'close': px, 'et': et})


def _last_15m_bar_seen(mod, decision):
    """Return the latest 15m bar start the macro-bias window contains."""
    seen = {}
    orig = mod._detect_15m_swings

    def spy(df):
        seen['last'] = df['et'].max()
        raise _Stop
    mod._detect_15m_swings = spy
    try:
        b = _bars(15, '2026-09-17 06:00', 40)
        try:
            mod.get_15m_macro_bias(b, b, pd.Timestamp(decision, tz=ET))
        except _Stop:
            pass
    finally:
        mod._detect_15m_swings = orig
    return seen['last']


def _last_5m_bar_seen(mod, decision):
    seen = {}
    orig = mod._detect_5m_swings_with_index

    def spy(df):
        seen['last'] = df['et'].max()
        raise _Stop
    mod._detect_5m_swings_with_index = spy
    try:
        b = _bars(5, '2026-09-17 10:00', 60)
        try:
            mod.check_5m_smt_confluence(b, b, pd.Timestamp(decision, tz=ET), 'LONG')
        except _Stop:
            pass
    finally:
        mod._detect_5m_swings_with_index = orig
    return seen['last']


def fvg_after_smt_clock_violations(signals: pd.DataFrame) -> pd.DataFrame:
    """Rows where an FVG_AFTER_SMT signal is not clocked at the FVG's third bar
    (smt_time != fvg_bar + 1 min) or decision_time != smt_time + 1 min."""
    s = signals[signals['entry_type'] == 'FVG_AFTER_SMT']
    smt = pd.to_datetime(s['smt_time'], utc=True)
    fvg = pd.to_datetime(s['fvg_bar'], utc=True)
    dec = pd.to_datetime(s['decision_time'], utc=True)
    one = pd.Timedelta(minutes=1)
    return s[(smt != fvg + one) | (dec != smt + one)]


class ClosedBarsOnly(unittest.TestCase):
    def test_15m_bias_excludes_forming_bar(self):
        for name in NEW:
            mod = importlib.import_module(name)
            # decision 13:44: the 13:30 bar closes at 13:45, so latest usable is 13:15
            self.assertEqual(_last_15m_bar_seen(mod, '2026-09-17 13:44'),
                             pd.Timestamp('2026-09-17 13:15', tz=ET), name)
            # decision exactly 13:45: the 13:30 bar has just closed and is usable
            self.assertEqual(_last_15m_bar_seen(mod, '2026-09-17 13:45'),
                             pd.Timestamp('2026-09-17 13:30', tz=ET), name)

    def test_5m_confluence_excludes_forming_bar(self):
        for name in NEW:
            mod = importlib.import_module(name)
            self.assertEqual(_last_5m_bar_seen(mod, '2026-09-17 13:44'),
                             pd.Timestamp('2026-09-17 13:35', tz=ET), name)
            self.assertEqual(_last_5m_bar_seen(mod, '2026-09-17 13:45'),
                             pd.Timestamp('2026-09-17 13:40', tz=ET), name)

    def test_base_versions_unchanged(self):
        """v8.8 (frozen) and v8.10 still read the forming bar: not modified."""
        for name in OLD:
            mod = importlib.import_module(name)
            self.assertEqual(_last_15m_bar_seen(mod, '2026-09-17 13:44'),
                             pd.Timestamp('2026-09-17 13:30', tz=ET), name)
            self.assertEqual(_last_5m_bar_seen(mod, '2026-09-17 13:44'),
                             pd.Timestamp('2026-09-17 13:40', tz=ET), name)


class ClockInvariantHelper(unittest.TestCase):
    def test_helper_flags_middle_bar_clock(self):
        ok = {'entry_type': 'FVG_AFTER_SMT', 'fvg_bar': '2026-09-17 13:43:00-04:00',
              'smt_time': '2026-09-17 13:44:00-04:00', 'decision_time': '2026-09-17 13:45:00-04:00'}
        bad = dict(ok, smt_time='2026-09-17 13:43:00-04:00', decision_time='2026-09-17 13:44:00-04:00')
        mkt = {'entry_type': 'SMT_IN_FVG', 'fvg_bar': None,
               'smt_time': '2026-09-17 13:43:00-04:00', 'decision_time': '2026-09-17 13:44:00-04:00'}
        out = fvg_after_smt_clock_violations(pd.DataFrame([ok, bad, mkt]))
        self.assertEqual(len(out), 1)
        self.assertEqual(out.iloc[0]['smt_time'], bad['smt_time'])


if __name__ == '__main__':
    unittest.main()
