"""Same-calibre EMA batch benchmark (R7), reproducible.

Calibre mirrors the Hikyuu article's setup: dual EMA(12/26) strict
crossover, signal at close t, execute at open t+1, full position,
independent account per instrument, equity curve + end performance as
separate outputs. Differences disclosed in the result JSON: Factor
keeps full gates (limit/suspension/T+1/lot) and full costs (commission
+ min commission + sell stamp tax + transfer fee + slippage), and both
with-loading and without-loading timings are reported.

Data honesty: the local real daily-bar store is empty (0 symbols,
verified R7) and network fetches were rate-limited / approval-timed
out, so this benchmark runs on a SEEDED SYNTHETIC panel with realistic
features (board mix, limit-clipped moves, suspensions, ST flags, open
gaps). It measures engine throughput only; it says nothing about
strategy returns and must never be quoted as real-market performance.
Point --npz at a real panel export to rerun on real data.

Usage: python benchmarks/ema_panel_benchmark.py [--out results.json]
"""
from __future__ import annotations

import argparse
import json
import platform
import statistics
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backtest.panel_engine import ema_cross_signals, run_panel_backtest  # noqa: E402

BARS = 2420  # ~10 trading years


def make_codes(n: int) -> list:
    codes = []
    prefixes = [("600", 0.30), ("000", 0.25), ("300", 0.20),
                ("688", 0.10), ("002", 0.10), ("920", 0.05)]
    i = 0
    while len(codes) < n:
        for pre, frac in prefixes:
            take = max(1, int(n * frac))
            for _ in range(take):
                if len(codes) >= n:
                    break
                codes.append(f"{pre}{i % 1000:03d}")
                i += 1
    return codes[:n]


def synth_panel(n: int, bars: int = BARS, seed: int = 20261229):
    rng = np.random.default_rng(seed)
    codes = make_codes(n)
    pct = np.array([0.20 if c[:3] in ("300", "688") else
                    0.30 if c[:3] == "920" else 0.10 for c in codes])
    is_st = rng.random((bars, n)) < 0.03
    pct_mat = np.where(is_st & (pct[None, :] == 0.10), 0.05, pct[None, :])
    drift = rng.normal(0.0002, 0.0004, n)
    vol = rng.uniform(0.012, 0.028, n)
    rets = rng.normal(drift[None, :], vol[None, :], (bars, n))
    rets = np.clip(rets, -pct_mat, pct_mat)
    start = rng.uniform(3, 80, n)
    close = start[None, :] * np.exp(np.cumsum(rets, axis=0))
    gap = np.clip(rng.normal(0, 0.004, (bars, n)), -pct_mat, pct_mat)
    open_p = np.empty_like(close)
    open_p[0] = close[0]
    open_p[1:] = close[:-1] * (1 + gap[1:])
    # keep open inside the day's limit band vs prev close
    prev = np.vstack([close[:1], close[:-1]])
    open_p = np.clip(open_p, prev * (1 - pct_mat), prev * (1 + pct_mat))
    volume = rng.uniform(1e5, 5e7, (bars, n))
    suspended = rng.random((bars, n)) < 0.005
    volume[suspended] = 0
    return codes, open_p, close, volume, is_st


def timeit(fn, repeats: int):
    times = []
    out = None
    for _ in range(repeats):
        t0 = time.perf_counter()
        out = fn()
        times.append(time.perf_counter() - t0)
    return statistics.median(times), times, out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="benchmarks/ema_panel_results.json")
    ap.add_argument("--tiers", default="10,100,1000,5325")
    args = ap.parse_args()
    tiers = [int(x) for x in args.tiers.split(",")]
    results = {
        "calibre": "EMA12/26 cross, signal close t, execute open t+1, "
                   "full position, per-instrument account, full gates "
                   "(limit/suspension/T+1/lot) + full costs",
        "data": "SEEDED SYNTHETIC panel (local real store empty: 0 symbols; "
                "eastmoney rate-limited, tdx network approval timed out). "
                "Throughput only, not strategy performance.",
        "bars_per_symbol": BARS,
        "machine": {"platform": platform.platform(),
                    "python": platform.python_version(),
                    "cpu_count": __import__("os").cpu_count()},
        "tiers": {},
    }
    # warm numba compile on a tiny panel so tiers measure steady state;
    # cold-compile time disclosed separately
    t0 = time.perf_counter()
    c, o, cl, v, st = synth_panel(4, bars=200)
    run_panel_backtest(c, o, cl, ema_cross_signals(cl), volume=v, is_st=st)
    results["numba_cold_compile_s"] = round(time.perf_counter() - t0, 3)

    for n in tiers:
        codes, open_p, close, volume, is_st = synth_panel(n)
        tmp = Path(__file__).with_name(f".ema_panel_{n}.npz")  # /tmp is 512M tmpfs
        # uncompressed panel format; compressed load dominated timings
        np.savez(tmp, open=open_p, close=close, volume=volume, is_st=is_st)
        repeats = 5 if n <= 1000 else 3

        def load_and_prepare():
            d = np.load(tmp)
            o, cl, v, s = d["open"], d["close"], d["volume"], d["is_st"]
            sig = ema_cross_signals(cl)
            return o, cl, v, s, sig

        load_med, _, prepared = timeit(load_and_prepare, repeats)
        o, cl, v, s, sig = prepared

        def curve():
            return run_panel_backtest(codes, o, cl, sig, volume=v, is_st=s)

        curve_med, curve_times, res = timeit(curve, repeats)
        perf_med, _, perf = timeit(lambda: res.performance(100_000.0), repeats)
        results["tiers"][str(n)] = {
            "symbols": n,
            "bars_total": int(n * BARS),
            "repeats": repeats,
            "load_prepare_median_s": round(load_med, 4),
            "curve_median_s": round(curve_med, 4),
            "curve_times_s": [round(x, 4) for x in curve_times],
            "performance_median_s": round(perf_med, 4),
            "with_loading_total_median_s": round(load_med + curve_med, 4),
            "total_trades": int(res.trade_count.sum()),
            "median_final_equity": float(np.median(res.final_equity)),
        }
        tmp.unlink(missing_ok=True)
        print(n, results["tiers"][str(n)])
    Path(args.out).write_text(json.dumps(results, indent=2, ensure_ascii=False))
    print("wrote", args.out)


if __name__ == "__main__":
    main()
