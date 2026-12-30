"""台账迭代2回归: miniQMT委托号/全局并发/列式kline/印花分段。"""
from types import SimpleNamespace
from unittest.mock import MagicMock

from core.api_security import SecurityMiddleware
from core.cost_model import CostModel
from core.services.analysis_service import AnalysisService
from core.trading.interfaces.miniqmt_trading_interface import (
    MiniQMTTradingInterface)
from core.trading.trading_types import ExecutionStatus


def _qmt():
    iface = MiniQMTTradingInterface.__new__(MiniQMTTradingInterface)
    iface.config = SimpleNamespace(account_id="acct1", account_type="STOCK")
    iface._account = "acct1"
    iface._logged_in = True
    iface._orders = {}
    iface._stats = {'total_cancels': 0, 'successful_cancels': 0,
                    'failed_cancels': 0}
    iface.logger = MagicMock()
    iface._trader = MagicMock()
    iface._trader.cancel_order_stock.return_value = 0
    return iface


def test_miniqmt_cancel_uses_exchange_id_not_local():
    iface = _qmt()
    res = iface.cancel_order("ORD20261230abcdef12",
                             exchange_order_id="12345")
    assert res.status == ExecutionStatus.SUCCESS
    _, kwargs = iface._trader.cancel_order_stock.call_args
    assert kwargs["order_id"] == 12345


def test_miniqmt_cancel_without_exchange_id_never_calls_trader():
    iface = _qmt()
    res = iface.cancel_order("ORD20261230abcdef12")
    assert res.status == ExecutionStatus.FAILED
    assert res.error_code == "NO_EXCHANGE_ORDER_ID"
    iface._trader.cancel_order_stock.assert_not_called()


def test_miniqmt_query_maps_status_and_object_fields():
    iface = _qmt()
    iface._trader.query_stock_orders.return_value = [SimpleNamespace(
        order_id=999, order_status=56, traded_volume=100, traded_price=10.5)]
    res = iface.query_order_status("ORDx", exchange_order_id=999)
    assert res.status == ExecutionStatus.SUCCESS
    assert res.details["order_status"] == "filled"
    assert res.details["filled_quantity"] == 100
    iface._trader.query_stock_orders.assert_called_once()


def test_miniqmt_query_unknown_status_code_fails():
    iface = _qmt()
    iface._trader.query_stock_orders.return_value = [SimpleNamespace(
        order_id=999, order_status=99, traded_volume=0, traded_price=0)]
    res = iface.query_order_status("ORDx", exchange_order_id=999)
    assert res.status == ExecutionStatus.FAILED
    assert res.error_code == "UNKNOWN_ORDER_STATUS"


def test_global_expensive_concurrency_cap_includes_admin():
    mw = SecurityMiddleware.__new__(SecurityMiddleware)
    mw._inflight = {}
    mw._global_inflight = 0
    import threading
    mw._inflight_lock = threading.Lock()
    mw.GLOBAL_EXPENSIVE = 3
    tenants = [SimpleNamespace(tenant_id=f"t{i}", plan="pro",
                               is_admin=(i == 0)) for i in range(4)]
    assert [mw._acquire(t, "/api/backtest") for t in tenants] == \
        [True, True, True, False]
    mw._release_id("t1")
    assert mw._acquire(tenants[3], "/api/backtest")
    assert mw._global_inflight == 3


def test_columnar_kline_converts():
    svc = AnalysisService.__new__(AnalysisService)
    col = {"date": ["2026-01-05", "2026-01-06"],
           "open": [10.0, 10.2], "high": [10.5, 10.6],
           "low": [9.8, 10.0], "close": [10.2, 10.4],
           "volume": [1000, 1200]}
    rows = svc._convert_kline_to_market_data("600000", col)
    assert len(rows) == 2


def test_stamp_tax_segment_dates():
    cm = CostModel()
    before = cm.fees(100000, is_sell=True, trade_date="2023-08-25")
    after = cm.fees(100000, is_sell=True, trade_date="2023-08-28")
    assert abs(before.stamp_tax - 100.0) < 1e-9
    assert abs(after.stamp_tax - 50.0) < 1e-9
