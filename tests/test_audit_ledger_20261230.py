"""审计台账 2026-12-30 优先残留回归: 分段下载/补后复验/download_mode分派。"""
import asyncio
from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from core.importdata.download_mode_plan import plan_download_segments
from core.services.incremental_data_analyzer import IncrementalDataAnalyzer


def test_plan_full_and_incremental():
    assert plan_download_segments('full', '2026-01-01', '2026-01-31') == [
        (date(2026, 1, 1), date(2026, 1, 31))]
    assert plan_download_segments('incremental', '2026-01-01', '2026-01-31',
                                  incremental_days=7) == [
        (date(2026, 1, 25), date(2026, 1, 31))]


def test_plan_gap_fill_segments_and_cap():
    # 2026-01-05 周一 .. 01-16 周五, 已有 01-07,08 -> 两段洞
    existing = {date(2026, 1, 7), date(2026, 1, 8)}
    segs = plan_download_segments('gap_fill', '2026-01-05', '2026-01-16',
                                  existing, gap_threshold=30)
    # 周末断段: 01-09 周五单独一段, 01-12..16 一段
    assert segs == [(date(2026, 1, 5), date(2026, 1, 6)),
                    (date(2026, 1, 9), date(2026, 1, 9)),
                    (date(2026, 1, 12), date(2026, 1, 16))]
    # 单段上限切分 (含周末连续日合并口径下 cap=3)
    segs = plan_download_segments('gap_fill', '2026-01-05', '2026-01-09',
                                  set(), gap_threshold=3)
    assert segs == [(date(2026, 1, 5), date(2026, 1, 7)),
                    (date(2026, 1, 8), date(2026, 1, 9))]


def test_plan_smart_recent30_and_unknown():
    segs = plan_download_segments('smart_fill', '2025-01-01', '2026-01-31',
                                  set(), completion_strategy='仅最近30天')
    assert segs and segs[0][0] >= date(2026, 1, 2)
    with pytest.raises(ValueError):
        plan_download_segments('bogus', '2026-01-01', '2026-01-02')


def test_analyzer_segments_from_missing():
    a = IncrementalDataAnalyzer.__new__(IncrementalDataAnalyzer)
    a.gap_fill_threshold = 2
    base = datetime(2026, 1, 5)
    missing = {base + timedelta(days=i) for i in (0, 1, 2, 5, 6)}
    assert a._segments_from_missing(missing) == [
        (base, base + timedelta(days=1)),
        (base + timedelta(days=2), base + timedelta(days=2)),
        (base + timedelta(days=5), base + timedelta(days=6))]


def _downloader():
    from core.services.enhanced_duckdb_data_downloader import (
        EnhancedDuckDBDataDownloader)
    dl = EnhancedDuckDBDataDownloader.__new__(EnhancedDuckDBDataDownloader)
    dl.completeness_checker = MagicMock()
    return dl


def test_segments_download_and_reverify_pass():
    dl = _downloader()
    dl._download_single_symbol = AsyncMock(return_value={'records_count': 2})
    chk = MagicMock(missing_dates=set())
    dl.completeness_checker.check_completeness = AsyncMock(return_value=chk)
    segs = [(datetime(2026, 1, 5), datetime(2026, 1, 6)),
            (datetime(2026, 1, 9), datetime(2026, 1, 9))]
    r = asyncio.run(dl._download_symbol_segments(
        '600519', segs, None, 'D', None, {datetime(2026, 1, 5)}))
    assert r == {'records_count': 4}
    assert dl._download_single_symbol.await_count == 2


def test_segments_reverify_still_missing_fails():
    dl = _downloader()
    dl._download_single_symbol = AsyncMock(return_value={'records_count': 2})
    chk = MagicMock(missing_dates={datetime(2026, 1, 5)})
    dl.completeness_checker.check_completeness = AsyncMock(return_value=chk)
    r = asyncio.run(dl._download_symbol_segments(
        '600519', [(datetime(2026, 1, 5), datetime(2026, 1, 6))],
        None, 'D', None, {datetime(2026, 1, 5)}))
    assert r['status'] == 'failed' and '补后复验仍缺1日' in r['error']


def test_expensive_compute_timeout_504_and_slot_held():
    from core.api_security import SecurityMiddleware

    class _T:
        tenant_id = "t1"; plan = "free"; is_admin = False

    class _Tenants:
        def authenticate(self, k): return _T()
        def check_quota(self, t): return True, {"month": "2026-12"}
        def meter(self, t, units=1): return True, {"month": "2026-12"}
        def refund(self, t, month=None, units=1): pass

    async def app(scope, receive, send):
        await receive()
        await asyncio.sleep(0.4)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    mw = SecurityMiddleware(app, _Tenants(), lambda k: True)
    mw.COMPUTE_TIMEOUT = 0.05
    sent = []

    async def send(msg): sent.append(msg)

    async def receive():
        return {"type": "http.request", "body": b"{}", "more_body": False}

    scope = {"type": "http", "path": "/api/backtest",
             "headers": [(b"x-api-key", b"k")], "client": ("127.0.0.1", 1)}

    async def run():
        await mw(scope, receive, send)
        # 已回 504, 但并发槽仍被真任务持有
        assert mw._inflight.get("t1") == 1
        await asyncio.sleep(0.5)
        assert mw._inflight.get("t1") is None  # 真结束才释放

    asyncio.run(run())
    statuses = [m["status"] for m in sent if m["type"] == "http.response.start"]
    assert statuses == [504]  # 迟到 200 被抑制, 不双发


def test_portfolio_columnar_metering_not_bypassed():
    import json
    from core.api_security import SecurityMiddleware as M
    body = json.dumps({"portfolio_data": {
        f"s{i}": {"close": [1] * 5000} for i in range(200)}}).encode()
    assert M._meter_units("/api/backtest", body) == 200  # 100万行/5000


def test_ssrf_fec0_and_metadata_webhook_blocked():
    import urllib.request
    import pytest as _pt
    from core.security.url_validator import (
        SSRFBlockedError, safe_urlopen, validate_url)
    assert validate_url("http://[fec0::1]/", dns_resolve=False)[0] is False
    req = urllib.request.Request("http://169.254.169.254/latest/meta-data/")
    with _pt.raises(SSRFBlockedError):
        safe_urlopen(req, timeout=1)


def test_evaluator_direction_precision_recall_sharpe():
    from core.ai.intelligent_selection.performance_evaluator import (
        PrecisionCalculator, RecallCalculator, SharpeRatioCalculator)
    preds = [{'value': v} for v in (100, 110, 105, 115)]
    acts = [{'value': v} for v in (100, 110, 120, 115)]
    # 方向: pred up/down/up, act up/up/down -> TP1 FP1 FN1
    assert PrecisionCalculator().calculate(preds, acts) == 0.5
    assert RecallCalculator().calculate(preds, acts) == 0.5
    # 全反向预测 Sharpe 应为负 (此前恒>=0)
    preds2 = [{'value': v} for v in (100, 90, 80, 90)]
    assert SharpeRatioCalculator().calculate(preds2, acts) < 0
