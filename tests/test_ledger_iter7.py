"""台账迭代7回归: S5 SSRF 钉 IP 防 DNS TOCTOU 重绑定。"""
import socket
import threading
import urllib.error
import urllib.request

import pytest

from core.security.url_validator import SSRFBlockedError, safe_urlopen


def _serve_once(response: bytes):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    captured = {}

    def run():
        conn, _ = srv.accept()
        captured["req"] = conn.recv(65536)
        conn.sendall(response)
        conn.close()
        srv.close()

    threading.Thread(target=run, daemon=True).start()
    return port, captured


def test_pinned_ip_resolves_once_and_host_header():
    port, captured = _serve_once(
        b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
    calls = {"resolve": 0, "connect": []}

    def resolver(host, p, proto=None):
        calls["resolve"] += 1
        # 第二次解析若发生将返回回环 (重绑定), 钉 IP 后不应再解析
        ip = "93.184.216.34" if calls["resolve"] == 1 else "127.0.0.1"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, p))]

    def connector(sockaddr, timeout=None):
        calls["connect"].append(sockaddr)
        return socket.create_connection(("127.0.0.1", port), timeout=timeout)

    req = urllib.request.Request(
        "http://example.com:18080/hook", data=b"{}",
        headers={"Content-Type": "application/json", "Host": "evil.local"})
    with safe_urlopen(req, timeout=5, _resolver=resolver,
                      _connector=connector) as resp:
        assert resp.status == 200
        assert resp.getcode() == 200
        assert resp.read() == b"ok"
    assert calls["resolve"] == 1
    assert calls["connect"] == [("93.184.216.34", 18080)]
    assert b"Host: example.com:18080" in captured["req"]
    assert b"evil.local" not in captured["req"]


def test_pinned_ip_any_blocked_resolution_rejected():
    def resolver(host, p, proto=None):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", p)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", p))]

    req = urllib.request.Request("http://example.com/hook")
    with pytest.raises(SSRFBlockedError):
        safe_urlopen(req, timeout=5, _resolver=resolver,
                     _connector=lambda *a, **k: (_ for _ in ()).throw(
                         AssertionError("不应连接")))


def test_pinned_redirect_not_followed():
    port, _ = _serve_once(
        b"HTTP/1.1 302 Found\r\nLocation: http://169.254.169.254/\r\n"
        b"Content-Length: 0\r\nConnection: close\r\n\r\n")

    def resolver(host, p, proto=None):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", p))]

    def connector(sockaddr, timeout=None):
        return socket.create_connection(("127.0.0.1", port), timeout=timeout)

    req = urllib.request.Request("http://example.com/hook")
    with pytest.raises(urllib.error.HTTPError) as ei:
        safe_urlopen(req, timeout=5, _resolver=resolver, _connector=connector)
    assert ei.value.code == 302


def test_ipo_no_limit_window():
    from core.quant_rules import limit_prices, tradeability
    # 科创板前5日无涨跌幅: +30% 仍可买; 第6日恢复20%门控
    assert tradeability("688001", 13.0, 10.0, listing_age_bars=3).can_buy
    assert not tradeability("688001", 13.0, 10.0, listing_age_bars=6).can_buy
    # 未知上市年龄保守门控
    assert not tradeability("688001", 13.0, 10.0).can_buy
    # 北交所首日无限制, 次日30%
    assert tradeability("920001", 14.0, 10.0, listing_age_bars=1).can_buy
    assert not tradeability("920001", 14.0, 10.0, listing_age_bars=2).can_buy
    # 主板注册制后前5日无限制; 注册制前首日 44/-36
    assert limit_prices(10.0, "600000", listing_age_bars=1) == (None, None)
    up, down = limit_prices(10.0, "600000", listing_age_bars=1,
                            list_date="2020-01-02")
    assert (up, down) == (14.4, 6.4)
    assert tradeability("600000", 13.0, 10.0, listing_age_bars=3).can_buy
    assert not tradeability("600000", 13.0, 10.0, listing_age_bars=6).can_buy
    assert limit_prices(10.0, "300001", listing_age_bars=5) == (None, None)


def test_panel_no_limit_matrix():
    import numpy as np
    from backtest.panel_engine import build_gate_masks
    price = np.array([[13.0], [13.0]])
    prev = np.array([[10.0], [10.0]])
    nl = np.array([[True], [False]])
    m = build_gate_masks(["688001"], price, prev_close=prev,
                         volume=np.ones((2, 1)), no_limit=nl)
    assert m.can_buy[0, 0] and not m.can_buy[1, 0]
    assert np.isnan(m.limit_up[0, 0])


def test_completeness_unknown_when_calendar_partial():
    import asyncio
    from datetime import datetime, timedelta
    from core.services.data_completeness_checker import DataCompletenessChecker

    chk = DataCompletenessChecker.__new__(DataCompletenessChecker)
    chk.db_manager = None
    chk.event_bus = type("E", (), {"publish": lambda self, e: None})()
    chk.db_path = "x"
    start, end = datetime(2026, 1, 5), datetime(2026, 3, 31)  # 周一至周二
    # 参考 bar 只覆盖最后两周, 个股与参考完全一致 -> 仍 unknown
    ref = {end - timedelta(days=i) for i in range(14)
           if (end - timedelta(days=i)).weekday() < 5}
    chk._get_existing_data_dates = lambda *a, **k: _coro(set(ref))

    async def fake_expected(s, e, sw=True):
        return set(ref), "reference_bars", "partial", {start}

    chk._expected_trading_dates = fake_expected
    r = asyncio.run(chk.check_completeness("600000", start, end))
    assert r.missing_dates == set()
    assert r.status == "unknown"
    assert r.calendar_coverage == "partial"


def _coro(v):
    async def _():
        return v
    return _()


def test_stop_loss_fills_next_bar_not_trigger_close():
    import pandas as pd
    from backtest.backtest_optimizer import VectorizedBacktestEngine
    # bar1 信号买入(bar2成交10), bar3 收盘跌破止损9.5触发, 应 bar4 成交
    data = pd.DataFrame({
        "close": [10.0, 10.0, 9.4, 9.3, 9.3],
        "signal": [1, 0, 0, 0, 0],
        "code": ["600000"] * 5,
        "volume": [100000] * 5,
    })
    out = VectorizedBacktestEngine().run_vectorized_backtest_with_risk(
        data, stop_loss_pct=0.05, slippage_pct=0.0)
    assert out["position"].iloc[2] > 0      # 触发 bar 未成交
    assert out["position"].iloc[3] == 0     # 次 bar 成交
    assert out["exit_reason"].iloc[3] == 1
    assert "next-bar" in out.attrs["stop_semantics"]


def test_unified_stop_loss_next_bar():
    import pandas as pd
    from backtest.unified_backtest_engine import UnifiedBacktestEngine
    data = pd.DataFrame({
        "close": [10.0, 10.0, 9.4, 9.3, 9.3, 9.3],
        "open": [10.0] * 6, "high": [10.0] * 6, "low": [9.0] * 6,
        "signal": [1, 0, 0, 0, 0, 0], "code": ["600000"] * 6,
        "volume": [1000000] * 6},
        index=pd.date_range("2026-01-05", periods=6, freq="B"))
    r = UnifiedBacktestEngine().run_backtest(
        data, stop_loss_pct=0.05, slippage_pct=0.0,
        enforce_risk_limits=False)
    trade = r["trades"][0]
    assert str(trade["exit_date"].date()) == "2026-01-08"  # 触发1-07次bar
    assert trade["exit_reason"] == "Stop Loss (next-bar)"
