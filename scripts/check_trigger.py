#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""觸發式排程閘門：平日 21:30 先輕量檢查，符合條件才啟動/繼續全市場掃描。

啟動條件（任一成立）：
  a) 掃描進行中：docs/scan_state.json 檢查點未完成 -> 接續，閘門不得擋下。
  b) 崩盤觸發：加權指數收盤較 5 個交易日前跌幅 >= 8%。
  c) VIX 恐慌觸發：美股 VIX 最近一個已收盤交易日 >= 40，
     或 VIX >= 30 且加權指數 5 個交易日跌幅 >= 5%。
  d) 保底：距上次啟動新一輪掃描 >= 30 天（含首次無狀態紀錄）。
b、c 共用 10 個交易日冷卻，避免恐慌期間天天全量掃描燒 FinMind 額度。

VIX 只當「全球恐慌、融資斷頭風險升高、值得提前掃描」的輔助訊號，
不當買賣訊號：歷史回測（1990-2026）VIX 觸及 30／40 後標普與台股
後續報酬確實偏高，但 VIX 跌到 14 就賣出會錯過後續漲幅、長期大幅
落後大盤，故不採「VIX 14 賣出」。VIX >= 30 單獨出現太頻繁
（2000 年後台股交易日口徑約每年 3.3 次冷卻後事件），
所以 30 要搭配台股已跌 5%，40 才單獨觸發。

手動觸發（workflow_dispatch）永遠跑，且不更新觸發狀態（可能是測試參數或接續，
不應影響保底/冷卻計算）。接續執行同樣不更新狀態；只有崩盤/保底啟動新一輪時
才寫入 docs/trigger_state.json，隨掃描結果一起 commit（掃描失敗時 commit 步驟
不執行，狀態變更不會被提交，隔天會重新判定）。

指數資料源：Yahoo Finance chart API（^TWII），失敗時 fallback 台灣證交所
FMTQIK 月資料（本月＋上月）。VIX 資料源：Yahoo（^VIX）優先，失敗
fallback CBOE 官方 VIX_History.csv；VIX 抓不到或超過 7 天未更新時
只忽略 VIX 條件，其餘規則照常。加權指數兩源都失敗時：接續中或
保底到期仍跑，否則不跑並印警告（不因檢查失敗而天天全量掃描燒額度）。

只用標準函式庫，不新增相依套件。輸出 should_run / reason 到 GITHUB_OUTPUT。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Optional

TAIPEI_TZ = timezone(timedelta(hours=8))

CRASH_DROP_PCT = -8.0          # 5 個交易日跌幅門檻（%）
CRASH_WINDOW_TRADING_DAYS = 5  # 與幾個交易日前比較
COOLDOWN_TRADING_DAYS = 10     # 崩盤觸發後冷卻交易日數（超過才可再觸發）
BASELINE_DAYS = 30             # 距上次啟動新一輪達此天數即保底執行
VIX_PANIC = 30.0               # VIX 恐慌門檻（需搭配台股跌幅）
VIX_PANIC_HIGH = 40.0          # VIX 極端恐慌門檻（單獨觸發）
VIX_TW_DROP_PCT = -5.0         # VIX >= 30 時要求的台股 5 交易日跌幅（%）
VIX_MAX_AGE_DAYS = 7           # VIX 資料超過此天數視為過期、忽略

YAHOO_URL = ("https://query1.finance.yahoo.com/v8/finance/chart/%5ETWII"
             "?range=3mo&interval=1d")
TWSE_FMTQIK_URL = ("https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK"
                   "?date={yyyymmdd}&response=json")
USER_AGENT = "Mozilla/5.0 (compatible; margin-ratio-trigger-check/1.0)"
VIX_YAHOO_URL = ("https://query1.finance.yahoo.com/v8/finance/chart/%5EVIX"
                 "?range=1mo&interval=1d")
VIX_CBOE_URL = "https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv"


# ---------------------------------------------------------------- 資料抓取

def _http_get_json(url: str, timeout: float = 20.0) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def parse_yahoo_closes(payload: dict) -> list:
    """Yahoo chart API 回應 -> [(date, close), ...] 依日期排序，濾掉空值。"""
    result = payload["chart"]["result"][0]
    timestamps = result["timestamp"]
    closes = result["indicators"]["quote"][0]["close"]
    series = []
    for ts, close in zip(timestamps, closes):
        if close is None:
            continue
        day = datetime.fromtimestamp(ts, tz=TAIPEI_TZ).date()
        series.append((day, float(close)))
    series.sort(key=lambda item: item[0])
    # 同日重複（盤中即時點）保留最後一筆
    deduped = {}
    for day, close in series:
        deduped[day] = close
    return sorted(deduped.items())


def parse_twse_closes(payload: dict) -> list:
    """證交所 FMTQIK 回應 -> [(date, close), ...]。

    data 每列：[日期(民國年/月/日), 成交股數, 成交金額, 成交筆數,
    發行量加權股價指數, 漲跌點數]
    """
    series = []
    for row in payload.get("data") or []:
        if len(row) < 5:
            continue
        parts = str(row[0]).strip().split("/")
        if len(parts) != 3:
            continue
        year = int(parts[0]) + 1911
        day = date(year, int(parts[1]), int(parts[2]))
        close = float(str(row[4]).replace(",", ""))
        series.append((day, close))
    series.sort(key=lambda item: item[0])
    return series


def fetch_index_closes(today: date,
                       get_json: Callable[[str], dict] = _http_get_json) -> Optional[list]:
    """抓加權指數日收盤序列；Yahoo 失敗 fallback 證交所，兩源失敗回 None。"""
    try:
        closes = parse_yahoo_closes(get_json(YAHOO_URL))
        if len(closes) > CRASH_WINDOW_TRADING_DAYS:
            return closes
        print(f"警告：Yahoo 指數資料不足（{len(closes)} 筆），改試證交所 FMTQIK")
    except Exception as exc:  # noqa: BLE001 - 任何抓取/解析失敗都走 fallback
        print(f"警告：Yahoo 指數抓取失敗（{exc}），改試證交所 FMTQIK")

    try:
        merged = {}
        # 本月＋上月，確保跨月時仍有足夠交易日可算 5 日跌幅與冷卻
        for offset in (0, 1):
            year, month = today.year, today.month - offset
            while month <= 0:
                month += 12
                year -= 1
            url = TWSE_FMTQIK_URL.format(yyyymmdd=f"{year:04d}{month:02d}01")
            for day, close in parse_twse_closes(get_json(url)):
                merged[day] = close
        closes = sorted(merged.items())
        if len(closes) > CRASH_WINDOW_TRADING_DAYS:
            return closes
        print(f"警告：證交所指數資料不足（{len(closes)} 筆）")
    except Exception as exc:  # noqa: BLE001
        print(f"警告：證交所 FMTQIK 抓取失敗（{exc}）")
    return None


def _http_get_text(url: str, timeout: float = 20.0) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def parse_cboe_vix_csv(text: str) -> list:
    """CBOE VIX_History.csv（DATE,OPEN,HIGH,LOW,CLOSE）-> [(date, close)]。"""
    series = {}
    for line in text.splitlines()[1:]:
        parts = [x.strip() for x in line.split(",")]
        if len(parts) < 5:
            continue
        try:
            day = datetime.strptime(parts[0], "%m/%d/%Y").date()
            series[day] = float(parts[4])
        except ValueError:
            continue
    return sorted(series.items())


def fetch_vix(get_json: Callable[[str], dict] = _http_get_json,
              get_text: Callable[[str], str] = _http_get_text) -> Optional[tuple]:
    """最近一個已收盤美股交易日的 (date, VIX close)；抓不到回 None。

    台北晚間檢查時，美股當日尚未開盤（或剛開盤未收盤），Yahoo
    日線最新一筆可能含盤中值；為避免用未收盤 VIX 觸發，只取
    日期早於台北今天的最後一筆。VIX 是輔助訊號，失敗回 None
    忽略即可，不影響崩盤與保底判定。
    """
    today = datetime.now(TAIPEI_TZ).date()
    for name, fn in (("Yahoo ^VIX",
                      lambda: parse_yahoo_closes(get_json(VIX_YAHOO_URL))),
                     ("CBOE",
                      lambda: parse_cboe_vix_csv(get_text(VIX_CBOE_URL)))):
        try:
            series = [(d, c) for d, c in fn() if d < today]
            if series:
                return series[-1]
            print(f"警告：{name} VIX 資料為空")
        except Exception as exc:  # noqa: BLE001 - 輔助訊號失敗不擋主規則
            print(f"警告：{name} VIX 抓取失敗：{exc}")
    return None


def vix_panic(vix: Optional[tuple], drop_pct: Optional[float],
              today: date) -> bool:
    """VIX 恐慌條件是否成立。vix 為 (date, close) 或 None。"""
    if not vix or drop_pct is None:
        return False
    vix_date, vix_close = vix
    if not (0 <= (today - vix_date).days <= VIX_MAX_AGE_DAYS):
        return False
    if vix_close >= VIX_PANIC_HIGH:
        return True
    return vix_close >= VIX_PANIC and drop_pct <= VIX_TW_DROP_PCT + 1e-9


# ---------------------------------------------------------------- 狀態讀寫

def load_json_file(path: str) -> Optional[dict]:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _parse_date(value) -> Optional[date]:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def scan_in_progress(scan_state: Optional[dict]) -> bool:
    """檢查點存在且未完成 -> 掃描進行中，必須接續。"""
    return bool(scan_state) and not scan_state.get("complete")


# ---------------------------------------------------------------- 判定邏輯

def crash_drop_pct(closes: list) -> Optional[float]:
    """最新收盤較 5 個交易日前漲跌幅（%）；資料不足回 None。"""
    if not closes or len(closes) <= CRASH_WINDOW_TRADING_DAYS:
        return None
    latest = closes[-1][1]
    base = closes[-1 - CRASH_WINDOW_TRADING_DAYS][1]
    if base <= 0:
        return None
    return (latest / base - 1.0) * 100.0


def trading_days_since(closes: list, since: date) -> int:
    """since 之後（不含當日）到最新交易日之間的交易日數。"""
    return sum(1 for day, _ in closes if day > since)


def decide(today: date, closes: Optional[list], trigger_state: Optional[dict],
           scan_state: Optional[dict], manual: bool = False,
           vix: Optional[tuple] = None) -> dict:
    """回傳 {should_run, reason, detail, new_state}；new_state 為 None 表示不更新狀態檔。"""
    state = trigger_state or {}
    last_cycle_start = _parse_date(state.get("last_cycle_start_date"))
    last_crash = _parse_date(state.get("last_crash_trigger_date"))

    if manual:
        return {"should_run": True, "reason": "manual",
                "detail": "手動觸發，永遠執行", "new_state": None}

    if scan_in_progress(scan_state):
        return {"should_run": True, "reason": "resume",
                "detail": "上一輪掃描未完成，接續檢查點執行", "new_state": None}

    baseline_due = (last_cycle_start is None
                    or (today - last_cycle_start).days >= BASELINE_DAYS)

    drop = crash_drop_pct(closes) if closes else None
    crash = drop is not None and drop <= CRASH_DROP_PCT + 1e-9
    panic = vix_panic(vix, drop, today)
    if crash or panic:
        cooldown_ok = (last_crash is None
                       or trading_days_since(closes, last_crash) > COOLDOWN_TRADING_DAYS)
        reason = "crash" if crash else "vix_panic"
        vix_text = f"VIX {vix[1]:.2f}（{vix[0]}）" if vix else "VIX 無資料"
        if cooldown_ok:
            latest_day = closes[-1][0]
            return {
                "should_run": True, "reason": reason,
                "detail": (f"加權指數 5 交易日跌幅 {drop:.2f}%"
                           f"（{closes[-1 - CRASH_WINDOW_TRADING_DAYS][0]} "
                           f"{closes[-1 - CRASH_WINDOW_TRADING_DAYS][1]:.2f} -> "
                           f"{latest_day} {closes[-1][1]:.2f}），{vix_text}，"
                           f"{'崩盤' if crash else 'VIX 恐慌'}觸發"),
                "new_state": {
                    "last_cycle_start_date": today.isoformat(),
                    # VIX 恐慌與崩盤共用冷卻，欄位沿用舊名相容既有狀態檔
                    "last_crash_trigger_date": latest_day.isoformat(),
                    "last_reason": reason,
                },
            }
        detail = (f"加權指數 5 交易日跌幅 {drop:.2f}%、{vix_text} 已達"
                  f"{'崩盤' if crash else 'VIX 恐慌'}門檻，"
                  f"但距上次觸發（{last_crash}）仍在 "
                  f"{COOLDOWN_TRADING_DAYS} 交易日冷卻內")
        if not baseline_due:
            return {"should_run": False, "reason": "cooldown",
                    "detail": detail, "new_state": None}
        # 冷卻中但保底到期：照保底跑，且不重置崩盤冷卻
        return {"should_run": True, "reason": "baseline",
                "detail": detail + "；保底到期，執行保底掃描",
                "new_state": _baseline_state(today, state)}

    if baseline_due:
        if last_cycle_start is None:
            detail = "無觸發狀態紀錄（首次），保底執行"
        else:
            detail = (f"距上次啟動新一輪（{last_cycle_start}）已 "
                      f"{(today - last_cycle_start).days} 天，保底執行")
        if drop is None:
            detail += "；指數資料抓取失敗，不影響保底判定"
        return {"should_run": True, "reason": "baseline",
                "detail": detail, "new_state": _baseline_state(today, state)}

    if drop is None:
        return {"should_run": False, "reason": "index_unavailable",
                "detail": "警告：指數資料抓取失敗且保底未到期，本次不執行",
                "new_state": None}

    vix_text = f"VIX {vix[1]:.2f}（{vix[0]}）" if vix else "VIX 無資料"
    return {"should_run": False, "reason": "no_trigger",
            "detail": (f"加權指數 5 交易日漲跌幅 {drop:.2f}%，{vix_text}，"
                       f"未達崩盤／VIX 恐慌觸發門檻；距上次啟動 "
                       f"{(today - last_cycle_start).days} 天，保底未到期"),
            "new_state": None}


def _baseline_state(today: date, old_state: dict) -> dict:
    """保底啟動新一輪：更新啟動日，保留上次崩盤觸發日（不重置冷卻）。"""
    return {
        "last_cycle_start_date": today.isoformat(),
        "last_crash_trigger_date": old_state.get("last_crash_trigger_date"),
        "last_reason": "baseline",
    }


# ---------------------------------------------------------------- 主程式

def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="融資維持率掃描觸發檢查")
    parser.add_argument("--scan-state", default="docs/scan_state.json")
    parser.add_argument("--trigger-state", default="docs/trigger_state.json")
    parser.add_argument("--event-name",
                        default=os.environ.get("GITHUB_EVENT_NAME", ""))
    args = parser.parse_args(argv)

    today = datetime.now(TAIPEI_TZ).date()
    manual = args.event_name == "workflow_dispatch"
    scan_state = load_json_file(args.scan_state)
    trigger_state = load_json_file(args.trigger_state)

    # 手動或接續中不需要指數資料，省一次外連
    closes = None
    vix = None
    if not manual and not scan_in_progress(scan_state):
        closes = fetch_index_closes(today)
        vix = fetch_vix()

    decision = decide(today, closes, trigger_state, scan_state,
                      manual=manual, vix=vix)
    print(f"觸發判定：should_run={str(decision['should_run']).lower()} "
          f"reason={decision['reason']}｜{decision['detail']}")

    if decision["new_state"] is not None:
        with open(args.trigger_state, "w", encoding="utf-8") as f:
            json.dump(decision["new_state"], f, ensure_ascii=False, indent=2)
            f.write("\n")
        print(f"已寫入觸發狀態 {args.trigger_state}（隨掃描結果一起 commit）")

    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        with open(github_output, "a", encoding="utf-8") as f:
            f.write(f"should_run={str(decision['should_run']).lower()}\n")
            f.write(f"reason={decision['reason']}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
