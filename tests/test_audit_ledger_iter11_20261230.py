"""台账迭代11: miniQMT官方xtquant形态(N1)。真机未验, mock官方签名。"""
from types import SimpleNamespace
from unittest.mock import MagicMock
import core.trading.interfaces.miniqmt_trading_interface as mq
from core.trading.interfaces.miniqmt_trading_interface import (
    MiniQMTConfig, MiniQMTTradingInterface)


def _iface(monkeypatch, trader, path=r"D:\QMT\userdata_mini"):
    monkeypatch.setattr(mq, "xttrader", SimpleNamespace(
        XtQuantTrader=MagicMock(return_value=trader)))
    monkeypatch.setattr(mq, "XTTRADER_AVAILABLE", True)
    monkeypatch.setattr(mq, "_ensure_xttrader_loaded", lambda: True)
    cfg = MiniQMTConfig(session_id=123, userdata_path=path,
                        account_id="1000000365")
    return MiniQMTTradingInterface(cfg)


def test_connect_login_disconnect_official_shape(monkeypatch):
    trader = MagicMock()
    trader.connect.return_value = 0
    trader.subscribe.return_value = 0
    iface = _iface(monkeypatch, trader)
    assert iface.connect() is True
    mq.xttrader.XtQuantTrader.assert_called_once_with(
        r"D:\QMT\userdata_mini", 123)
    trader.start.assert_called_once_with()
    trader.connect.assert_called_once_with()
    assert iface.login() is True
    trader.subscribe.assert_called_once()
    iface.disconnect()
    trader.unsubscribe.assert_called_once()
    trader.stop.assert_called_once_with()
    assert iface._connected is False and iface._logged_in is False


def test_connect_without_userdata_path_fails_closed(monkeypatch):
    trader = MagicMock()
    iface = _iface(monkeypatch, trader, path="")
    assert iface.connect() is False
    mq.xttrader.XtQuantTrader.assert_not_called()


def test_subscribe_failure_not_logged_in(monkeypatch):
    trader = MagicMock()
    trader.connect.return_value = 0
    trader.subscribe.return_value = -1
    iface = _iface(monkeypatch, trader)
    assert iface.connect() is True
    assert iface.login() is False
    assert iface._logged_in is False


def test_fund_positions_attribute_objects(monkeypatch):
    trader = MagicMock()
    iface = _iface(monkeypatch, trader)
    iface._connected = iface._logged_in = True
    iface._trader = trader
    iface._account = "1000000365"
    trader.query_stock_asset.return_value = SimpleNamespace(
        total_asset=1000.0, cash=400.0, market_value=600.0,
        frozen_cash=10.0)
    fund = iface.query_fund_info("1000000365")
    assert fund["total_asset"] == 1000.0 and fund["cash"] == 400.0
    trader.query_stock_positions.return_value = [SimpleNamespace(
        stock_code="600000.SH", volume=100, can_use_volume=100,
        open_price=10.0, market_value=1100.0)]
    pos = iface.query_positions("1000000365")
    assert pos[0]["symbol"] == "600000.SH" and pos[0]["quantity"] == 100


def test_multiworker_env_rejected():
    import os, subprocess, sys
    env = dict(os.environ, WEB_CONCURRENCY="4")
    r = subprocess.run([sys.executable, "-c", "import api_server"],
                       capture_output=True, text=True, env=env, timeout=120)
    assert r.returncode != 0
    assert "多worker" in (r.stderr + r.stdout)


def test_connection_pool_save_propagates_set_failure():
    from core.database.connection_pool_config import (
        ConnectionPoolConfig, ConnectionPoolConfigManager)
    svc = MagicMock()
    svc.set.return_value = False
    svc.get.return_value = {}
    mgr = ConnectionPoolConfigManager.__new__(ConnectionPoolConfigManager)
    mgr.config_service = svc
    assert mgr.save_pool_config(ConnectionPoolConfig()) is False
    assert mgr.save_adaptive_pool_config("p", {"enabled": True}) is False
    svc.set.return_value = True
    assert mgr.save_pool_config(ConnectionPoolConfig()) is True
