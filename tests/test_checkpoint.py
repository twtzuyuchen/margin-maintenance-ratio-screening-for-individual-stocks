#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""離線單元測試：時間預算、檢查點接續、部分結果標示、優先順序。

全部使用合成資料與假 process_fn，不呼叫 FinMind、不耗額度。
執行：python -m unittest discover -s tests -v
"""

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location(
    "fetch_margin_ratio", os.path.join(ROOT, "scripts", "fetch_margin_ratio.py"))
mod = importlib.util.module_from_spec(spec)
sys.modules["fetch_margin_ratio"] = mod
spec.loader.exec_module(mod)

TAIPEI_TZ = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 24, 21, 30, tzinfo=TAIPEI_TZ)


def cand(sid):
    return {"stock_id": sid, "stock_name": f"股{sid}", "market": "twse", "industry": "測試"}


def result(sid, ratio):
    return mod.StockResult(
        stock_id=sid, stock_name=f"股{sid}", market="twse", industry="測試",
        close_price=50.0, margin_balance_lots=100.0, est_cost=70.0,
        financing_ratio=0.6, ratio_pct=ratio, note="")


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def advance(self, sec):
        self.t += sec


class TestTimeBudgetAndResume(unittest.TestCase):
    def test_budget_stops_and_writes_partial_then_resume_completes(self):
        candidates = [cand(f"{i:04d}") for i in range(1, 11)]  # 10 檔
        clock = FakeClock()

        def slow_process(info):
            clock.advance(60)  # 每檔花 60 秒
            return result(info["stock_id"], 120.0)  # 全部符合 <130

        # 第一輪：預算 250 秒 -> 處理 5 檔後在第 6 檔前檢查 clock=300>=250 停止
        # （第 5 檔開始時 clock=240 < 250 可處理，處理完 clock=300）
        plan = mod.plan_cycle(None, candidates, mod.scan_params(), NOW)
        outcome = mod.process_candidates(
            plan["remaining"], process_fn=slow_process, deadline_monotonic=250,
            alerts=plan["alerts"], processed_ids=set(), attempts={},
            threshold=130.0, clock=clock)
        progress = mod.build_progress(plan, outcome, NOW)
        self.assertFalse(progress["complete"])
        self.assertEqual(progress["processed"], 5)
        self.assertEqual(progress["total"], 10)
        self.assertEqual(progress["coverage_pct"], 50.0)
        self.assertEqual(progress["stopped_reason"], "time_budget")
        self.assertEqual(len(outcome["alerts"]), 5)

        # 存檢查點 -> 下一輪接續：只剩未處理 5 檔，已符合清單不重複
        with tempfile.TemporaryDirectory() as tmp:
            mod.save_state(mod.make_state(plan, outcome, progress, mod.scan_params()), tmp)
            state = mod.load_state(tmp)
        plan2 = mod.plan_cycle(state, candidates, mod.scan_params(),
                               NOW + timedelta(days=1))
        self.assertTrue(plan2["resume"])
        self.assertEqual([c["stock_id"] for c in plan2["remaining"]],
                         ["0006", "0007", "0008", "0009", "0010"])
        self.assertEqual(len(plan2["alerts"]), 5)

        clock2 = FakeClock()
        outcome2 = mod.process_candidates(
            plan2["remaining"], process_fn=slow_process, deadline_monotonic=10_000,
            alerts=plan2["alerts"], processed_ids=set(plan2["processed_ids"]),
            attempts=dict(plan2["attempts"]), threshold=130.0, clock=clock2)
        progress2 = mod.build_progress(plan2, outcome2, NOW + timedelta(days=1))
        self.assertTrue(progress2["complete"])
        self.assertEqual(progress2["coverage_pct"], 100.0)
        self.assertEqual(len(outcome2["alerts"]), 10)

    def test_params_mismatch_or_stale_cycle_starts_fresh(self):
        candidates = [cand("0001"), cand("0002")]
        state = {
            "complete": False, "params": mod.scan_params(),
            "cycle_started_at": NOW.isoformat(),
            "processed_ids": ["0001"], "attempts": {}, "alerts": [],
        }
        other_params = dict(mod.scan_params(), threshold=120.0)
        plan = mod.plan_cycle(state, candidates, other_params, NOW)
        self.assertFalse(plan["resume"])
        self.assertEqual(len(plan["remaining"]), 2)

        stale = dict(state, cycle_started_at=(NOW - timedelta(days=30)).isoformat())
        plan = mod.plan_cycle(stale, candidates, mod.scan_params(), NOW)
        self.assertFalse(plan["resume"])

        done = dict(state, complete=True)
        plan = mod.plan_cycle(done, candidates, mod.scan_params(), NOW)
        self.assertFalse(plan["resume"])

    def test_failed_stock_retried_next_run_then_abandoned_after_max(self):
        candidates = [cand("0001"), cand("0002")]

        def flaky(info):
            if info["stock_id"] == "0001":
                raise RuntimeError("boom")
            return result(info["stock_id"], 150.0)  # 不符合門檻

        plan = mod.plan_cycle(None, candidates, mod.scan_params(), NOW)
        outcome = mod.process_candidates(
            plan["remaining"], process_fn=flaky, deadline_monotonic=10_000,
            alerts=[], processed_ids=set(), attempts={}, threshold=130.0,
            clock=FakeClock())
        self.assertFalse(outcome["complete"])  # 0001 待重試，本輪不完整
        self.assertEqual(outcome["attempts"], {"0001": 1})
        self.assertEqual(outcome["newly_processed"], 1)

        # 連續失敗達上限後放棄該檔，整輪可完成
        outcome2 = mod.process_candidates(
            [cand("0001")], process_fn=flaky, deadline_monotonic=10_000,
            alerts=[], processed_ids={"0002"},
            attempts={"0001": mod.MAX_ATTEMPTS_PER_STOCK - 1},
            threshold=130.0, clock=FakeClock())
        self.assertTrue(outcome2["complete"])
        self.assertIn("0001", outcome2["processed_ids"])

    def test_budget_exceeded_exception_from_process_fn_is_partial(self):
        def rate_limited(info):
            raise mod.TimeBudgetExceeded("rate limit wait exceeds budget")

        outcome = mod.process_candidates(
            [cand("0001")], process_fn=rate_limited, deadline_monotonic=10_000,
            alerts=[], processed_ids=set(), attempts={}, threshold=130.0,
            clock=FakeClock())
        self.assertFalse(outcome["complete"])
        self.assertEqual(outcome["newly_processed"], 0)  # 零進度：main 會保留舊輸出
        self.assertEqual(outcome["stopped_reason"], "time_budget")


class TestPriorityOrder(unittest.TestCase):
    def test_previous_alerts_first_then_margin_value(self):
        candidates = [cand("0001"), cand("0002"), cand("0003"), cand("0004")]
        snapshot = {
            "0001": {"close": 10.0, "balance": 100},    # 市值 1,000
            "0002": {"close": 100.0, "balance": 100},   # 市值 10,000
            "0003": {"close": 50.0, "balance": 100},    # 市值 5,000，但上一輪符合
            # 0004 無快照 -> 最後
        }
        ordered = mod.order_candidates(candidates, snapshot, priority_ids=["0003"])
        self.assertEqual([c["stock_id"] for c in ordered],
                         ["0003", "0002", "0001", "0004"])


class TestPartialLabelling(unittest.TestCase):
    def test_partial_outputs_labelled_in_html_json_csv(self):
        progress = {"complete": False, "processed": 5, "total": 10, "remaining": 5,
                    "coverage_pct": 50.0, "cycle_started_at": NOW.isoformat(),
                    "updated_at": NOW.isoformat(), "stopped_reason": "time_budget"}
        previous = {"generated_at": "2026-10-20T21:56:57+08:00", "count": 26,
                    "stocks": []}
        with tempfile.TemporaryDirectory() as tmp:
            mod.write_outputs([result("0001", 110.0)], NOW, progress=progress,
                              previous_complete=previous, output_dir=tmp)
            with open(os.path.join(tmp, "index.html"), encoding="utf-8") as f:
                html = f.read()
            with open(os.path.join(tmp, "margin_ratio_alert.json"), encoding="utf-8") as f:
                data = json.load(f)
            with open(os.path.join(tmp, "margin_ratio_alert.csv"), encoding="utf-8-sig") as f:
                csv_text = f.read()

        self.assertIn("部分結果：覆蓋率 50.0%", html)
        self.assertIn("不是全市場完整篩選結果", html)
        self.assertIn("上一輪完整結果", html)
        self.assertFalse(data["progress"]["complete"])
        self.assertEqual(data["progress"]["coverage_pct"], 50.0)
        self.assertEqual(data["previous_complete"]["count"], 26)
        self.assertTrue(csv_text.startswith("# 部分結果：覆蓋率 50.0%"))
        self.assertIn("部分結果,50.0", csv_text)

    def test_complete_outputs_labelled_complete(self):
        progress = {"complete": True, "processed": 10, "total": 10, "remaining": 0,
                    "coverage_pct": 100.0, "cycle_started_at": NOW.isoformat(),
                    "updated_at": NOW.isoformat(), "stopped_reason": ""}
        with tempfile.TemporaryDirectory() as tmp:
            mod.write_outputs([result("0001", 110.0)], NOW, progress=progress,
                              output_dir=tmp)
            with open(os.path.join(tmp, "index.html"), encoding="utf-8") as f:
                html = f.read()
            with open(os.path.join(tmp, "margin_ratio_alert.csv"), encoding="utf-8-sig") as f:
                csv_text = f.read()
        self.assertIn("完整結果", html)
        self.assertNotIn("部分結果：覆蓋率", html)
        self.assertFalse(csv_text.startswith("#"))
        self.assertIn("完整結果,100.0", csv_text)

    def test_read_previous_complete_legacy_and_partial(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 舊格式（無 progress）視為完整結果
            with open(os.path.join(tmp, "margin_ratio_alert.json"), "w",
                      encoding="utf-8") as f:
                json.dump({"generated_at": "2026-10-20", "count": 1,
                           "stocks": [{"stock_id": "0001"}]}, f)
            prev = mod.read_previous_complete(tmp)
            self.assertEqual(prev["count"], 1)

            # 部分結果檔：回傳其 previous_complete，不把部分當完整
            with open(os.path.join(tmp, "margin_ratio_alert.json"), "w",
                      encoding="utf-8") as f:
                json.dump({"progress": {"complete": False}, "count": 0, "stocks": [],
                           "previous_complete": prev}, f)
            self.assertEqual(mod.read_previous_complete(tmp)["count"], 1)


if __name__ == "__main__":
    unittest.main()
