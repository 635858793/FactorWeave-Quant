"""本地性能基线文件比对 (批次4: performance_baseline 接本地基线)。

独立纯标准库模块, 不依赖 GUI/服务容器, 可直接进 CI:
    python -m core.performance_baseline_compare \
        --baseline perf_baseline.json --current perf_current.json
    # 回退超容差 exit 1; --update 把 current 写为新基线 (原子替换)

基线文件格式: {"metrics": {"startup_time_ms": 123.4, ...},
               "meta": {...}} 或扁平 {"startup_time_ms": 123.4}。
方向: time/duration/memory/cpu/latency 类越小越好, 其余默认越小
越好并在结果中标注 direction, 调用方可传 higher_is_better 集合。
缺失指标单列 missing, 不假装通过: 基线有而当前无 = 回退候选报错。
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional

_LOWER_BETTER_HINTS = ("time", "duration", "memory", "cpu", "latency",
                       "elapsed", "cost", "size", "rss")


@dataclass
class BaselineComparison:
    regressions: List[str] = field(default_factory=list)
    improvements: List[str] = field(default_factory=list)
    missing: List[str] = field(default_factory=list)
    changes: Dict[str, Dict[str, float]] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return not self.regressions and not self.missing


def _coerce_metrics(data) -> Dict[str, float]:
    if not isinstance(data, dict):
        raise ValueError("baseline/current must be a JSON object")
    raw = data.get("metrics", data)
    if not isinstance(raw, dict) or not raw:
        raise ValueError("metrics must be a non-empty object")
    metrics: Dict[str, float] = {}
    for name, value in raw.items():
        if isinstance(value, dict):  # {"value": x, "unit": ...} 形状
            value = value.get("value")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"metric {name!r} is not numeric: {value!r}")
        if not math.isfinite(float(value)):
            raise ValueError(f"metric {name!r} is not finite")
        metrics[str(name)] = float(value)
    return metrics


def load_metrics(path) -> Dict[str, float]:
    with open(path, "r", encoding="utf-8") as fh:
        return _coerce_metrics(json.load(fh))


def save_baseline(path, metrics: Dict[str, float],
                  meta: Optional[dict] = None) -> None:
    """原子写基线文件 (tmp + os.replace), 防半写损坏基线。"""
    payload = {"metrics": _coerce_metrics({"metrics": metrics}),
               "meta": meta or {}}
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2,
                      sort_keys=True)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def compare_metrics(current: Dict[str, float], baseline: Dict[str, float],
                    tolerance_pct: float = 5.0,
                    higher_is_better: Iterable[str] = ()) -> BaselineComparison:
    if tolerance_pct < 0:
        raise ValueError("tolerance_pct must be >= 0")
    current = _coerce_metrics({"metrics": current})
    baseline = _coerce_metrics({"metrics": baseline})
    higher = set(higher_is_better or ())
    result = BaselineComparison()
    for name in sorted(baseline):
        if name not in current:
            result.missing.append(name)
            continue
        base, cur = baseline[name], current[name]
        if base == 0:
            change = 0.0 if cur == 0 else math.inf
        else:
            change = (cur - base) / abs(base) * 100.0
        lower_better = name not in higher
        result.changes[name] = {
            "baseline": base, "current": cur,
            "change_percent": change,
            "direction": "lower" if lower_better else "higher",
        }
        worse = change if lower_better else -change
        if worse > tolerance_pct:
            result.regressions.append(
                f"{name}: {base} -> {cur} ({change:+.1f}%)")
        elif worse < -tolerance_pct:
            result.improvements.append(
                f"{name}: {base} -> {cur} ({change:+.1f}%)")
    return result


def compare_files(current_path, baseline_path, tolerance_pct: float = 5.0,
                  higher_is_better: Iterable[str] = ()) -> BaselineComparison:
    return compare_metrics(load_metrics(current_path),
                           load_metrics(baseline_path),
                           tolerance_pct=tolerance_pct,
                           higher_is_better=higher_is_better)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="本地性能基线比对")
    parser.add_argument("--baseline", required=True)
    parser.add_argument("--current", required=True)
    parser.add_argument("--tolerance-pct", type=float, default=5.0)
    parser.add_argument("--higher-is-better", default="",
                        help="逗号分隔的越大越好指标名")
    parser.add_argument("--update", action="store_true",
                        help="把 current 写为新基线后退出 0")
    args = parser.parse_args(argv)
    current = load_metrics(args.current)
    if args.update:
        save_baseline(args.baseline, current,
                      meta={"source": str(args.current)})
        print(f"baseline updated: {args.baseline} ({len(current)} metrics)")
        return 0
    if not os.path.exists(args.baseline):
        print(f"baseline not found: {args.baseline} "
              "(first run: use --update)", file=sys.stderr)
        return 2
    result = compare_metrics(
        current, load_metrics(args.baseline),
        tolerance_pct=args.tolerance_pct,
        higher_is_better=[s for s in args.higher_is_better.split(",") if s])
    for line in result.improvements:
        print(f"IMPROVED {line}")
    for line in result.regressions:
        print(f"REGRESSION {line}")
    for name in result.missing:
        print(f"MISSING {name} (in baseline, absent in current)")
    print("PASS" if result.passed else "FAIL")
    return 0 if result.passed else 1


if __name__ == "__main__":
    sys.exit(main())
