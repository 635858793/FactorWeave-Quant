"""Fetch real A-share daily bars from Tencent public kline endpoint.

Purpose: R8 real-data panel benchmark input. Eastmoney push2 was
rate-limited and the local DuckDB store is empty, so this uses the
Tencent fqkline endpoint (qfq adjusted). Output is a long CSV plus a
provenance JSON. The symbol set is whatever the caller passes; the
default sample is a disclosed convenience sample of liquid codes
found in this repo's tests, NOT a market universe and NOT suitable
for return claims (survivorship/selection bias).

Usage:
  python benchmarks/fetch_real_daily_tencent.py \
      --codes 600519,000001 --start 2015-01-05 --end 2024-12-30 \
      --out benchmarks/real_daily_sample.csv
"""
from __future__ import annotations

import argparse
import csv
import json
import time
import urllib.request
from pathlib import Path

DEFAULT_CODES = (
    "600519,000001,000002,300750,600036,000858,688981,002415,000725,"
    "600887,300059,601318,601398,600900,000063,002304,300033,688012,"
    "600031,000338,002027,300142,601941,600028,000100,002049,688036,"
    "300015,600009,000021,002065,688111,600048,000157,301029,688188,"
    "002317,300408,600015,000946,688122,002013,300347,600000,000895"
).split(",")

URL = ("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
       "?param={sym},day,{start},{end},800,hfq")


def tencent_symbol(code: str) -> str:
    return ("sh" if code[0] in "69" else "sz") + code


def fetch(code: str, start: str, end: str) -> list:
    # endpoint caps count at 800 and returns param error above that;
    # chunk into <=3-year windows and dedupe by date
    from datetime import date, timedelta
    s = date.fromisoformat(start); e = date.fromisoformat(end)
    merged = {}
    cur = s
    while cur <= e:
        win_end = min(e, cur + timedelta(days=3 * 366))
        for row in _fetch_window(code, cur.isoformat(), win_end.isoformat()):
            merged[row["date"]] = row
        cur = win_end + timedelta(days=1)
        time.sleep(0.2)
    return [merged[k] for k in sorted(merged)]


def _fetch_window(code: str, start: str, end: str) -> list:
    sym = tencent_symbol(code)
    req = urllib.request.Request(
        URL.format(sym=sym, start=start, end=end),
        headers={"User-Agent": "Mozilla/5.0"})
    payload = None
    for attempt in range(4):  # endpoint intermittently returns 501
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            break
        except Exception:
            if attempt == 3:
                raise
            time.sleep(1.5 * (attempt + 1))
    node = payload.get("data", {}).get(sym, {})
    rows = node.get("hfqday") or node.get("day") or []
    out = []
    for r in rows:  # date, open, close, high, low, volume[, ...]
        if len(r) < 6:
            continue
        out.append({
            "code": code, "date": r[0], "open": float(r[1]),
            "close": float(r[2]), "high": float(r[3]),
            "low": float(r[4]), "volume": float(r[5]),
        })
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--codes", default=",".join(DEFAULT_CODES))
    ap.add_argument("--start", default="2015-01-05")
    ap.add_argument("--end", default="2024-12-30")
    ap.add_argument("--out", default="benchmarks/real_daily_sample.csv")
    ap.add_argument("--sleep", type=float, default=0.3)
    args = ap.parse_args()

    codes = [c.strip() for c in args.codes.split(",") if c.strip()]
    all_rows, per_code, failures = [], {}, {}
    for code in codes:
        try:
            rows = fetch(code, args.start, args.end)
        except Exception as exc:  # honest failure record, no fabrication
            failures[code] = f"{type(exc).__name__}: {exc}"[:200]
            rows = []
        per_code[code] = len(rows)
        all_rows.extend(rows)
        print(code, len(rows))
        time.sleep(args.sleep)

    out = Path(args.out)
    with out.open("w", newline="") as fh:
        writer = csv.DictWriter(
            fh, fieldnames=["code", "date", "open", "close",
                            "high", "low", "volume"])
        writer.writeheader()
        writer.writerows(all_rows)
    meta = {
        "source": "Tencent fqkline hfq (qfq gives negative early prices for high-dividend names) (web.ifzq.gtimg.cn)",
        "start": args.start, "end": args.end,
        "codes_requested": codes, "bars_per_code": per_code,
        "failures": failures, "total_bars": len(all_rows),
        "bias_note": "convenience sample, not a universe; "
                     "throughput/realism check only, no return claims",
    }
    out.with_suffix(".meta.json").write_text(
        json.dumps(meta, indent=2, ensure_ascii=False))
    print("total", len(all_rows), "failures", failures)


if __name__ == "__main__":
    main()
