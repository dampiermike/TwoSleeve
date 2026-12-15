#!/usr/bin/env python3
"""
TwoSleeves — freshness gate.

Exits 1 unless every live data file in json/ has a bar for the most recent
COMPLETED NYSE session before today (the runner fires at 15:10 CT, before
EODHD posts today's bar, so on a normal day the newest bar is yesterday's
session).

Why: on 2026-11-23..27 the EODHD refresh failed for every symbol (no network)
and the daily signal still ran — and was texted out — on 2026-11-19 data.

    python3 two_sleeve_check_freshness.py                  # gate against today
    python3 two_sleeve_check_freshness.py --today 2026-11-27
"""
from __future__ import annotations

import argparse
import calendar
import json
import sys
from datetime import date, timedelta
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent / "json"
# Same symbols two_sleeve_update_data.py refreshes.
FILES = ["QQQ_US", "TQQQ_US", "SPY_US", "SPXL_US", "GLD_US", "BIL_US",
         "VIX_INDX", "TLT_US", "XLE_US", "XLV_US"]


def nyse_holidays(year: int) -> set[date]:
    """NYSE full-day closures, rule-based (same logic as TECL's validate_freshness)."""
    def nth_weekday(month, weekday, n):
        days = [d for d in range(1, calendar.monthrange(year, month)[1] + 1)
                if date(year, month, d).weekday() == weekday]
        return date(year, month, days[n if n < 0 else n - 1])

    def observed(d):
        if d.weekday() == 5:
            return d - timedelta(days=1)
        if d.weekday() == 6:
            return d + timedelta(days=1)
        return d

    a, b, c = year % 19, year // 100, year % 100
    d_, e = b // 4, b % 4
    g = (8 * b + 13) // 25
    h = (19 * a + b - d_ - g + 15) % 30
    i, k = c // 4, c % 4
    lterm = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 19 * lterm) // 433
    month = (h + lterm - 7 * m + 90) // 25
    day = (h + lterm - 7 * m + 33 * month + 19) % 32
    good_friday = date(year, month, day) - timedelta(days=2)

    return {
        observed(date(year, 1, 1)), nth_weekday(1, 0, 3), nth_weekday(2, 0, 3),
        good_friday, nth_weekday(5, 0, -1), observed(date(year, 6, 19)),
        observed(date(year, 7, 4)), nth_weekday(9, 0, 1), nth_weekday(11, 3, 4),
        observed(date(year, 12, 25)),
    }


def prior_session(today: date) -> date:
    d = today - timedelta(days=1)
    hol = nyse_holidays(d.year) | nyse_holidays(d.year - 1)
    while d.weekday() >= 5 or d in hol:
        d -= timedelta(days=1)
    return d


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--today", help="YYYY-MM-DD override (testing)")
    args = ap.parse_args()
    today = date.fromisoformat(args.today) if args.today else date.today()
    expected = prior_session(today)
    print(f"  expected last bar: {expected}  (prior NYSE session to {today})")

    stale = 0
    for name in FILES:
        path = DATA_DIR / f"{name}.json"
        try:
            rows = json.load(open(path))
            latest = max(date.fromisoformat(r["date"]) for r in rows
                         if isinstance(r, dict) and "date" in r)
        except Exception as exc:
            print(f"  {name:<10} UNREADABLE — {exc}")
            stale += 1
            continue
        ok = latest >= expected
        stale += not ok
        print(f"  {name:<10} {latest}  {'ok' if ok else 'STALE'}")

    if stale:
        print(f"  ❌ {stale} file(s) stale — refusing to generate a signal on old data.")
        return 1
    print("  ✅ all files current")
    return 0


if __name__ == "__main__":
    sys.exit(main())
