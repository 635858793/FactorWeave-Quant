"""iter188 行为回归：单类概率反转/终态确认/假健康/未来泄漏/回执裸真值。"""
import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def test_single_class_training_not_buy_probability():
    from core.services.ai_stock_selector_service import AIStockSelector
    sel = AIStockSelector()
    X = pd.DataFrame({'f1': range(10), 'f2': range(10)})
    sel.train_model(X, pd.Series([0] * 10))
    assert sel.is_trained is not True
    with pytest.raises(Exception):
        sel.predict(X)


def test_terminal_order_not_confirmable_and_no_default_account():
    from core.services.trading_confirmation_service import (
        TradingConfirmationService)
    from core.services.trading_service import (
        OrderSide, OrderStatus, OrderType, TradingOrder)
    from core.containers.service_container import ServiceContainer
    svc = TradingConfirmationService(ServiceContainer())
    o = TradingOrder('o2', '600000', 'x', OrderType.LIMIT, OrderSide.BUY,
                     100, Decimal('10'))
    assert o.account_id is None
    ok, _ = svc.validate_order(o)
    assert ok is False


def test_failed_container_report_not_healthy_no_fresh_wash():
    from datetime import datetime, timedelta
    from core.services.service_health_monitor import ServiceHealthMonitor
    mon = ServiceHealthMonitor()
    mon.register_service('svc')
    m = mon._service_metrics['svc']
    m.timestamp = datetime.now() - timedelta(hours=2)
    mon._process_container_health_report(
        {'services': {'svc': {'status': 'failed', 'error': 'down'}}})
    summary = mon.get_health_summary()
    assert summary.get('healthy_services', 0) == 0
    age = (datetime.now() - mon._service_metrics['svc'].timestamp).total_seconds()
    assert age > 3600


def test_import_config_typo_enabled_rejected():
    from core.importdata.import_config_manager import (
        DataSourceConfig, ImportTaskConfig)
    with pytest.raises(Exception):
        DataSourceConfig.from_dict({'enabledd': False})
    with pytest.raises(Exception):
        ImportTaskConfig.from_dict({'enabledd': False})


def test_bettafish_failed_receipt_not_ready():
    from core.agents.bettafish_agent import BettaFishAgent
    agent = BettaFishAgent.__new__(BettaFishAgent)
    # 直接验判定口径：失败回执不算 ready
    from core.bool_parsing import receipt_ok
    for bad in ('false', {'error': 'down'}, 0, False):
        assert receipt_ok(bad, none_ok=True) is False
    assert receipt_ok(None, none_ok=True) is True


def test_csrf_referer_spoof_rejected():
    from core.security.cwe_defenses import verify_origin_referer
    allowed = ['https://example.com']
    assert verify_origin_referer(None, 'https://example.com.evil.com/x', allowed) is False
    assert verify_origin_referer(None, 'https://example.com@evil.com/x', allowed) is False
    assert verify_origin_referer(None, 'https://example.com/x', allowed) is True


def test_quota_corrupt_used_fail_closed():
    from core.api_tenancy import _parse_used
    with pytest.raises(Exception):
        _parse_used('999,999')
    assert _parse_used(5) == 5


def test_backtest_level_typo_rejected():
    from backtest.unified_backtest_engine import UnifiedBacktestEngine
    with pytest.raises(Exception):
        UnifiedBacktestEngine(backtest_level='profesional')


def test_plugin_failed_not_activated_by_false_receipt():
    from core.services.plugin_service import PluginService
    svc = PluginService.__new__(PluginService)
    # 回执判定口径：字符串 false 不算初始化成功
    from core.bool_parsing import receipt_ok
    assert receipt_ok('false') is False
    assert receipt_ok({'success': False}) is False
    assert receipt_ok(iter([1])) is False


def test_market_cap_bool_rejected():
    from core.services.market_cap_calculator import StockMarketCapCalculator
    calc = StockMarketCapCalculator()
    r = calc.calculate(True, {'total_shares': 1000})
    assert getattr(r, 'market_cap', None) != 1000.0
    r2 = calc.calculate(10, {'total_shares': True})
    assert getattr(r2, 'market_cap', None) != 10.0


def test_preprocess_identity_conflict_rejected():
    from data.data_preprocessing import preprocess_data
    idx = pd.date_range('2026-01-01', periods=30)
    df = pd.DataFrame({'symbol': '000001', 'code': '600000',
                       'open': 10.0, 'high': 10.0, 'low': 10.0,
                       'close': 10.0, 'volume': 100}, index=idx)
    with pytest.raises(Exception):
        preprocess_data(df)


def test_anomaly_interpolation_all_nan_not_success():
    from core.ai.data_anomaly_detector import DataAnomalyDetector
    det = DataAnomalyDetector.__new__(DataAnomalyDetector)
    ok, info, _ = det._perform_interpolation(
        pd.Series([np.nan] * 5), 'linear')
    assert ok is False


def test_order_analyzer_custom_requires_range():
    from core.trading.order_analyzer import AnalysisPeriod, OrderAnalyzer
    an = OrderAnalyzer.__new__(OrderAnalyzer)
    with pytest.raises(Exception):
        an._get_period_range(AnalysisPeriod.CUSTOM)
    with pytest.raises(Exception):
        an._coerce_period('monthh')


def test_order_service_unknown_period_not_day():
    from core.trading.order_service import OrderService
    svc = OrderService.__new__(OrderService)
    svc.analyzer = SimpleNamespace(
        analyze_order_timing=lambda p: {'period': str(p)})
    svc.last_analysis_error = None
    r = svc.analyze_order_timing('monthh')
    assert r.get('assessed') is False and 'error' in r
