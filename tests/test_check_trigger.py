#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""離線單元測試：觸發式排程閘門（崩盤觸發 / 冷卻 / 保底 / 接續 / 抓取失敗）。

網路抓取全部 mock，不連外、不耗額度。
執行：python -m unittest discover -s tests -v
"""

import importlib.util
import os
import sys
import unittest
from datetime import date, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location(
    "check_trigger", os.path.join(ROOT, "scripts", "check_trigger.py"))
mod = importlib.util.module_from_spec(spec)
sys.modules["check_trigger"] = mod
spec.loader.exec_module(mod)

TODAY = date(2026, 12, 24)  # 週四


def closes_series(values, end=TODAY):
    """把收盤價清單對齊到 end 往回推的連續日期（測試用，不分假日）。"""
    start = end - timedelta(days=len(values) - 1)
    return [(start + timedelta(days=i), float(v)) for i, v in enumerate(values)]


def state(cycle_start, crash=None):
    return {"last_cycle_start_date": cycle_start.isoformat() if cycle_start else None,
            "last_crash_trigger_date": crash.isoformat() if crash else None,
            "last_reason": "baseline"}


RECENT = state(TODAY - timedelta(days=5))  # 保底未到期


class TestCrashTrigger(unittest.TestCase):
    def test_exactly_minus_8pct_triggers(self):
        closes = closes_series([100, 99, 98, 96, 94, 92])  # 92/100 = -8.00%
        d = mod.decide(TODAY, closes, RECENT, None)
        self.assertTrue(d["should_run"])
        self.assertEqual(d["reason"], "crash")
        self.assertEqual(d["new_state"]["last_crash_trigger_date"], TODAY.isoformat())
        self.assertEqual(d["new_state"]["last_cycle_start_date"], TODAY.isoformat())

    def test_minus_7_9pct_does_not_trigger(self):
        closes = closes_series([100, 99, 98, 96, 94, 92.1])  # -7.9%
        d = mod.decide(TODAY, closes, RECENT, None)
        self.assertFalse(d["should_run"])
        self.assertEqual(d["reason"], "no_trigger")
        self.assertIsNone(d["new_state"])

    def test_cooldown_blocks_retrigger(self):
        # 上次崩盤觸發在 5 個交易日前，仍在 10 交易日冷卻內
        closes = closes_series([100] * 6 + [100, 99, 98, 96, 94, 92])
        last_crash = closes[-6][0]
        d = mod.decide(TODAY, closes, state(TODAY - timedelta(days=5), last_crash), None)
        self.assertFalse(d["should_run"])
        self.assertEqual(d["reason"], "cooldown")

    def test_after_cooldown_can_trigger_again(self):
        # 上次崩盤觸發在 11 個交易日前，冷卻已過
        closes = closes_series([100] * 12 + [100, 99, 98, 96, 94, 92])
        last_crash = closes[-12][0]
        self.assertEqual(mod.trading_days_since(closes, last_crash), 11)
        d = mod.decide(TODAY, closes, state(TODAY - timedelta(days=15), last_crash), None)
        self.assertTrue(d["should_run"])
        self.assertEqual(d["reason"], "crash")

    def test_baseline_during_cooldown_runs_without_resetting_cooldown(self):
        closes = closes_series([100] * 6 + [100, 99, 98, 96, 94, 92])
        last_crash = closes[-6][0]
        old = state(TODAY - timedelta(days=40), last_crash)  # 保底到期
        d = mod.decide(TODAY, closes, old, None)
        self.assertTrue(d["should_run"])
        self.assertEqual(d["reason"], "baseline")
        # 保底不重置崩盤冷卻：上次崩盤觸發日保留
        self.assertEqual(d["new_state"]["last_crash_trigger_date"],
                         last_crash.isoformat())


class TestBaseline(unittest.TestCase):
    def test_no_state_file_triggers_baseline(self):
        closes = closes_series([100, 100, 100, 100, 100, 100])
        d = mod.decide(TODAY, closes, None, None)
        self.assertTrue(d["should_run"])
        self.assertEqual(d["reason"], "baseline")

    def test_baseline_due_at_30_days(self):
        closes = closes_series([100] * 6)
        d = mod.decide(TODAY, closes, state(TODAY - timedelta(days=30)), None)
        self.assertTrue(d["should_run"])
        self.assertEqual(d["reason"], "baseline")

    def test_baseline_not_due_at_29_days(self):
        closes = closes_series([100] * 6)
        d = mod.decide(TODAY, closes, state(TODAY - timedelta(days=29)), None)
        self.assertFalse(d["should_run"])


class TestResumeAndManual(unittest.TestCase):
    def test_scan_in_progress_always_runs(self):
        # 即使未觸發、保底未到期、指數抓不到，進行中必接續
        d = mod.decide(TODAY, None, RECENT, {"complete": False})
        self.assertTrue(d["should_run"])
        self.assertEqual(d["reason"], "resume")
        self.assertIsNone(d["new_state"])  # 接續不更新觸發狀態

    def test_completed_scan_does_not_force_run(self):
        closes = closes_series([100] * 6)
        d = mod.decide(TODAY, closes, RECENT, {"complete": True})
        self.assertFalse(d["should_run"])

    def test_manual_always_runs_without_state_update(self):
        d = mod.decide(TODAY, None, RECENT, None, manual=True)
        self.assertTrue(d["should_run"])
        self.assertEqual(d["reason"], "manual")
        self.assertIsNone(d["new_state"])


class TestIndexUnavailable(unittest.TestCase):
    def test_fetch_failure_and_baseline_not_due_skips(self):
        d = mod.decide(TODAY, None, RECENT, None)
        self.assertFalse(d["should_run"])
        self.assertEqual(d["reason"], "index_unavailable")

    def test_fetch_failure_but_baseline_due_runs(self):
        d = mod.decide(TODAY, None, state(TODAY - timedelta(days=31)), None)
        self.assertTrue(d["should_run"])
        self.assertEqual(d["reason"], "baseline")

    def test_fetch_failure_but_resume_runs(self):
        d = mod.decide(TODAY, None, RECENT, {"complete": False})
        self.assertTrue(d["should_run"])


class TestParsingAndFetch(unittest.TestCase):
    def test_parse_yahoo(self):
        # 用固定 timestamp：2026-12-18 01:30 UTC = 台北 09:30
        from datetime import datetime, timezone
        ts = [int(datetime(2026, 12, d, 1, 30, tzinfo=timezone.utc).timestamp())
              for d in range(18, 24)]
        payload = {"chart": {"result": [{
            "timestamp": ts,
            "indicators": {"quote": [{"close": [100.0, None, 98.0, 96.0, 94.0, 92.0]}]},
        }]}}
        closes = mod.parse_yahoo_closes(payload)
        self.assertEqual([c for _, c in closes], [100.0, 98.0, 96.0, 94.0, 92.0])
        self.assertEqual(closes[0][0], date(2026, 12, 18))

    def test_parse_twse(self):
        payload = {"data": [
            ["115/12/17", "1", "2", "3", "28,000.50", "-10.00"],
            ["115/12/18", "1", "2", "3", "27,500.25", "-500.25"],
        ]}
        closes = mod.parse_twse_closes(payload)
        self.assertEqual(closes, [(date(2026, 12, 17), 28000.50),
                                  (date(2026, 12, 18), 27500.25)])

    def test_fetch_falls_back_to_twse(self):
        twse_payload = {"data": [
            [f"115/12/{d:02d}", "1", "2", "3", "100.00", "0"]
            for d in range(10, 25)]}

        def fake_get(url):
            if "yahoo" in url:
                raise OSError("blocked")
            return twse_payload

        closes = mod.fetch_index_closes(TODAY, get_json=fake_get)
        self.assertIsNotNone(closes)
        self.assertGreater(len(closes), 5)

    def test_fetch_both_sources_fail_returns_none(self):
        def fake_get(url):
            raise OSError("down")

        self.assertIsNone(mod.fetch_index_closes(TODAY, get_json=fake_get))


class TestVixPanicTrigger(unittest.TestCase):
    VIX_DAY = TODAY - timedelta(days=1)

    def test_vix_40_alone_triggers(self):
        closes = closes_series([100, 100, 100, 100, 100, 99])  # 台股只跌 1%
        d = mod.decide(TODAY, closes, RECENT, None, vix=(self.VIX_DAY, 40.0))
        self.assertTrue(d["should_run"])
        self.assertEqual(d["reason"], "vix_panic")
        self.assertEqual(d["new_state"]["last_reason"], "vix_panic")
        self.assertEqual(d["new_state"]["last_crash_trigger_date"],
                         TODAY.isoformat())

    def test_vix_30_plus_twii_minus_5pct_triggers(self):
        closes = closes_series([100, 99, 98, 97, 96, 95])
        d = mod.decide(TODAY, closes, RECENT, None, vix=(self.VIX_DAY, 30.0))
        self.assertTrue(d["should_run"])
        self.assertEqual(d["reason"], "vix_panic")

    def test_vix_30_but_twii_only_minus_4_9pct_no_trigger(self):
        closes = closes_series([100, 99, 98, 97, 96, 95.1])
        d = mod.decide(TODAY, closes, RECENT, None, vix=(self.VIX_DAY, 30.0))
        self.assertFalse(d["should_run"])

    def test_vix_29_9_plus_twii_minus_6pct_no_trigger(self):
        closes = closes_series([100, 99, 98, 96, 95, 94])
        d = mod.decide(TODAY, closes, RECENT, None, vix=(self.VIX_DAY, 29.9))
        self.assertFalse(d["should_run"])

    def test_vix_14_is_not_a_signal(self):
        closes = closes_series([100] * 6)
        d = mod.decide(TODAY, closes, RECENT, None, vix=(self.VIX_DAY, 14.0))
        self.assertFalse(d["should_run"])

    def test_stale_vix_ignored(self):
        closes = closes_series([100, 100, 100, 100, 100, 99])
        d = mod.decide(TODAY, closes, RECENT, None,
                       vix=(TODAY - timedelta(days=14), 45.0))
        self.assertFalse(d["should_run"])

    def test_no_vix_data_crash_still_triggers(self):
        closes = closes_series([100, 99, 98, 96, 94, 92])
        d = mod.decide(TODAY, closes, RECENT, None, vix=None)
        self.assertTrue(d["should_run"])
        self.assertEqual(d["reason"], "crash")

    def test_crash_takes_precedence_over_vix(self):
        closes = closes_series([100, 99, 98, 96, 94, 92])
        d = mod.decide(TODAY, closes, RECENT, None, vix=(self.VIX_DAY, 45.0))
        self.assertEqual(d["reason"], "crash")

    def test_vix_shares_cooldown_with_crash(self):
        closes = closes_series([100] * 11 + [99])
        last_crash = closes[-6][0]
        d = mod.decide(TODAY, closes,
                       state(TODAY - timedelta(days=5), last_crash), None,
                       vix=(self.VIX_DAY, 45.0))
        self.assertFalse(d["should_run"])
        self.assertEqual(d["reason"], "cooldown")

    def test_parse_cboe_vix_csv(self):
        series = mod.parse_cboe_vix_csv(
            "DATE,OPEN,HIGH,LOW,CLOSE\n"
            "12/22/2026,15.0,16.0,14.5,15.68\n"
            "12/23/2026,15.68,15.69,14.69,14.83\n")
        self.assertEqual(series[-1], (date(2026, 12, 23), 14.83))

    def test_fetch_vix_falls_back_to_cboe(self):
        def boom(url):
            raise OSError("blocked")
        v = mod.fetch_vix(
            get_json=boom,
            get_text=lambda url: "DATE,OPEN,HIGH,LOW,CLOSE\n"
                                 "12/23/2026,1,1,1,31.5\n")
        self.assertEqual(v, (date(2026, 12, 23), 31.5))

    def test_fetch_vix_both_fail_returns_none(self):
        def boom(url):
            raise OSError("down")
        self.assertIsNone(mod.fetch_vix(get_json=boom, get_text=boom))


if __name__ == "__main__":
    unittest.main()
